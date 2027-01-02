/* The Inbox as a queue you clear (design: inbox-redesign.html, owner-approved):
   which part of the Inbox each item belongs in, in what order, which items
   are one decision and so one row, and the person's triage of the day (Done,
   Later, Put back), kept in this window and its storage.

   Two parts: Needs you (stopped work and other items that need action)
   and From the team (news from the team). The engine says which
   (InboxItemDTO.inbox_group, inbox_team.group); an item from an engine that
   doesn't yet, by the same kinds and share roles. */

import type { InboxItemDTO } from "../../api/schema";
import { isNotice } from "../../components/ProviderSwitch/ProviderSwitch";
import { formatTime } from "../../lib/timeFormat";
import { OWNERSHIP_KINDS, isShelfOnly, itemKey, prDecision, seenAt } from "./items";

export type Part = "wait" | "team";

/* inbox_team.TEAM_KINDS: team news by default (a plan assigned to the person, or a part ready to start, waits on them). */
const TEAM_KINDS = ["signoff_progress", "shared_doc_comment", "signed_off", "changes_requested", "org_notice", "shared_with_you", "plan_approved",
  "plan_compared", "plan_taken", "plan_released", "plan_moved", "plan_admin_released", "plan_as_built", "plan_updated", "part_moved"];

export function partOf(item: InboxItemDTO): Part {
  if (isShelfOnly(item)) return "team";
  if (item.inbox_group) return item.inbox_group === "from_team" ? "team" : "wait";
  if (item.kind === "shared_with_you" && item.share_role === "comment") return "wait";
  return TEAM_KINDS.includes(item.kind) ? "team" : "wait";
}

const STOPPED_KINDS = [
  "permission", "question", "paused", "waiting", "handover", "provider_switch", "credentials", "login", "setup", "plan_paused", "failed", "merge_failed",
];

/* A waiting chat row can also be a request for new work. Only permissions and
   questions from an agent hold up a session. */
export const isStopped = (item: InboxItemDTO) => {
  const chat = item.chat;
  if (!chat) return STOPPED_KINDS.includes(item.kind) || (item.kind === "visual" && ((item.held_tasks ?? 0) > 0 || (item.visual_has_choice ?? item.reason === "asks you to choose")));
  const senderKind = chat.sender_kind ?? chat.sender?.kind;
  return !!chat.waiting && (item.kind === "permission" ||
    (item.kind === "chat_question" && ["agent", "own_supervisor", "supervisor"].includes(senderKind ?? "")));
};

const isPersonMessage = (item: InboxItemDTO) =>
  item.kind !== "chat_unsent" && item.chat && (item.chat.sender_kind ?? item.chat.sender?.kind ?? "person") === "person";
const priority = (item: InboxItemDTO) => item.kind === "paused" ? 0 : isStopped(item) && (item.held_tasks ?? 0) > 1 ? 1 : isStopped(item) ? 2 : isPersonMessage(item) ? 3 : 4;

/* ---- Team chat rows (card c2; docs/design/team-chat/spec.md 5.9) ---- */

/* The Inbox kinds a Team chat row has (inbox_team.CHAT_KINDS, and the daemon's own `chat_unsent`); a chat
   permission keeps `permission`. */
export const CHAT_KINDS = ["chat_mention", "chat_direct", "chat_thread_reply", "chat_question", "chat_answer", "chat_told", "chat_work_request",
  "chat_rule_suggestion",
  "chat_unsent"];
export const isChat = (item: InboxItemDTO) => !!item.chat;

/* @ mentions and direct messages live in chat only: kept in the feed and activeRows for
   notifications and the app icon count, omitted from the Inbox page unless waiting. */
export const isChatOnly = (item: InboxItemDTO): boolean =>
  (item.kind === "chat_mention" || item.kind === "chat_direct") && !item.chat?.waiting;

/* What the person set for Team chat: their default level (ChatMeDTO.notify), the conversations they muted,
   and a pause (epoch seconds). */
export interface ChatPrefs {
  notify?: string | null;
  muted?: ReadonlySet<string>;
  pauseUntil?: number | null;
}

/* Notification level leaves Inbox visibility alone (spec 5.9). Waiting chat rows
   always show. Of the other chat rows in a muted conversation, only mentions show. */
export function chatShown(item: InboxItemDTO, prefs?: ChatPrefs | null): boolean {
  const chat = item.chat;
  if (!chat || !prefs || chat.waiting) return true;
  if (prefs.muted?.has(chat.conv)) return item.kind === "chat_mention";
  return true;
}

/* Whether a chat row's level lets it notify: "nothing" never does, "mentions" (direct messages, mentions and
   @here) leaves out replies in followed threads, and any other level notifies. */
const levelNotifies = (item: InboxItemDTO, prefs: ChatPrefs) =>
  prefs.notify === "nothing" ? false : prefs.notify === "mentions" ? item.kind !== "chat_thread_reply" : true;

/* Whether a new row raises a system notification: a non-chat row always; a chat row that shows (in a muted
   conversation, only a mention of the person does) and whose level lets it notify. The pause is applied by
   watchInbox, which holds it. */
export function chatNotifies(item: InboxItemDTO, prefs?: ChatPrefs | null): boolean {
  if (!item.chat || !prefs) return true;
  return chatShown(item, prefs) && levelNotifies(item, prefs);
}

/* Whether notifications for chat rows are paused at `now` (ms). */
export const chatPaused = (prefs: ChatPrefs | null | undefined, now = Date.now()) =>
  !!prefs?.pauseUntil && prefs.pauseUntil * 1000 > now;

/* One row of the queue: one item, or several that are one decision (a teammate's review requests, a
   design's comment threads, an admin's notices). `key` is the first item's itemKey, or the group's. */
export interface Row {
  key: string;
  part: Part;
  kind: string;
  items: InboxItemDTO[];
}

export const isOwnNextStep = (row: Row) => ["pr_ready", "pr_failed", "plan_approved", "plan_compared", "plan_ship_ready", "proposed_checks", "sync_conflict", "chat_rule_suggestion"].includes(row.kind);

/* A visual that asks nothing: listed under Docs to review, outside Needs you; the badge and the alerts count it. */
export const isDocToReview = (row: Row) => row.kind === "visual" && row.items[0].reason === "visual is ready" && !row.items[0].visual_has_choice;

const personKey = (item: InboxItemDTO) => item.from_person?.sub ?? item.from_person?.name ?? "";

/* The rows of one part, in order. Comment threads on one design are one row (its threads inside);
   two or more review requests or shares waiting on you from one person, or notices from the org, are one row as well. */
export function rowsOf(items: InboxItemDTO[], part: Part, prefs?: ChatPrefs | null): Row[] {
  const mine = items.filter((i) => partOf(i) === part && chatShown(i, prefs));
  const ordered = part === "wait"
    ? mine.map((item, at) => ({ item, at, since: seenAt(item) })).sort((a, b) =>
      priority(a.item) - priority(b.item) || (priority(a.item) === 1 ? (b.item.held_tasks ?? 0) - (a.item.held_tasks ?? 0) : 0)
      || a.since - b.since || a.at - b.at).map((x) => x.item)
    : mine;
  const rows: Row[] = [];
  const byGroup = new Map<string, Row>();
  for (const item of ordered) {
    const group = item.kind === "shared_doc_comment" ? `thread:${item.doc ?? ""}`
      : item.kind === "review_requested" && personKey(item) ? `asks:${personKey(item)}`
      // Only shares waiting on you: they leave the group once read, while Done hides a team row by its key.
      : item.kind === "shared_with_you" && part === "wait" && personKey(item) ? `shares:${personKey(item)}`
      : item.kind === "org_notice" ? "notices"
      // A held request's item_key names its group first (InboxScreen.tsx).
      : item.kind === "permission" && !item.chat && item.item_key ? item.item_key.split("\n")[0] : null;
    const found = group ? byGroup.get(group) : undefined;
    if (found) {
      found.items.push(item);
      continue;
    }
    const row: Row = { key: item.kind === "permission" && group ? group : itemKey(item), part, kind: item.kind, items: [item] };
    rows.push(row);
    if (group) byGroup.set(group, row);
  }
  for (const row of rows) if (row.items.length > 1 && row.kind !== "shared_doc_comment" && row.kind !== "permission") row.key = `group:${row.kind}:${personKey(row.items[0])}`;
  return rows;
}

/* A row's team keys (POST /inbox/read), and whether any of them is unread. */
export const teamKeys = (row: Row) => row.items.map((i) => i.item_key).filter((k): k is string => !!k);
export const unread = (row: Row) => row.items.some((i) => !isShelfOnly(i) && i.read === false);

/* What a row shows, to tell a row the person cleared from the same row changed since (new comments, another sign-off). */
export const rowSig = (row: Row) => JSON.stringify(row.items.map((i) =>
  prDecision(i) ?? [i.item_key, i.reason, i.excerpt, i.signoff?.signed, i.detail, i.request_id,
    ...(i.kind === "review_requested" ? [i.plan_version] : []),
    ...(i.media_stories?.flatMap((story) => story.drafts.map((draft) => [draft.id, draft.revision])) ?? [])]));

/* A notice the Inbox files under Done today rather than as waiting: news, not a request. Counts (sidebar, tray) and
   the queue both use this one predicate, so they agree. */
export const isNoticeRow = (row: Row) => ["pr_opened", "idle_stopped", "provider_update"].includes(row.kind)
  || (row.kind === "provider_switch_back" && isNotice(row.items[0]));

/* The kinds, as tabs once the queue holds more than eight items. */
export const TABS: { key: string; label: string; kinds: string[] }[] = [
  { key: "questions", label: "Questions", kinds: ["question", "paused", "waiting"] },
  { key: "permissions", label: "Permissions", kinds: ["permission"] },
  { key: "reviews", label: "Reviews", kinds: ["review_requested", "review", "merge_failed", "changes_requested"] },
  { key: "prs", label: "PRs", kinds: ["pr_ready", "pr_failed", "pr_opened", "github_review"] },
  { key: "plans", label: "Plans", kinds: ["plan", "plan_revision_requested", "plan_paused", "plan_approved", "plan_compare", "plan_compared", "plan_ship_ready", "plan_offer", "signoff_progress", "signed_off", "visual", "shared_with_you", "access_requested", ...OWNERSHIP_KINDS] },
  { key: "comments", label: "Comments", kinds: ["shared_doc_comment", "doc"] },
  { key: "notices", label: "Notices", kinds: ["org_notice", "org_blocked"] },
  { key: "media", label: "Encore", kinds: ["media_batch", "media_digest", "media_offer", "media_hosting_interest", "media_post_blocked"] },
];
export const TABS_FROM = 8;

/* How long ago, as the queue says it. */
export function ageOf(ms: number): string {
  const s = Math.max(0, ms / 1000);
  if (s < 60) return "just now";
  if (s < 3600) return `${Math.floor(s / 60)}m`;
  if (s < 86400) return `${Math.floor(s / 3600)}h`;
  return `${Math.floor(s / 86400)}d`;
}

/* An agent's wait past thirty minutes: its age turns orange. */

/* ---- The person's triage, kept for the day in this window's storage ---- */

/* One line of Done today: what was done (Answered, Opened PR, Read, Done, Set aside), on what, where, when,
   and whether Put back brings the row back (a row set aside or cleared here; a dismissal sent to the engine
   is not undone). */
export interface DoneEntry {
  key: string;
  what: string;
  text: string;
  where: string;
  at: number;
  back: boolean;
}

interface Triage {
  day: string;
  done: DoneEntry[];
  /* Timed entries are keyed by member item. The original row links them to Put back. */
  later: Record<string, { until: number; sig?: string; rowKey?: string }>;
  /* Team rows cleared with Done, as they read when cleared: a change brings them back. */
  cleared: Record<string, string>;
}

const STORE = "brindle.inbox.triage";
const today = (now = Date.now()) => new Date(now).toDateString();
/* Read from storage on first use, not at import. */
let triage: Triage | null = null;
const listeners = new Set<() => void>();
let dueTimer: ReturnType<typeof setTimeout> | undefined;

/* The queue, sidebar and tray observe the same deadline, even when the Inbox is closed. */
function scheduleTriage() {
  clearTimeout(dueTimer);
  if (listeners.size === 0) return;
  const now = Date.now();
  const t = triageState();
  const midnight = new Date(now).setHours(24, 0, 0, 0);
  // A cleared permission lapses at midnight: wake then, so the row comes back without another change.
  const lapses = Object.keys(t.cleared).length ? [midnight] : [];
  const due = Math.min(...Object.values(t.later)
    .filter((entry) => entry.sig === undefined && entry.until > now)
    .map((entry) => entry.until), ...lapses);
  if (Number.isFinite(due)) {
    const delay = Math.min(due - now, 2 ** 31 - 1);
    dueTimer = setTimeout(triageChanged, delay);
  }
}

function triageChanged() {
  scheduleTriage();
  for (const listener of listeners) listener();
}

function load(): Triage {
  const empty: Triage = { day: today(), done: [], later: {}, cleared: {} };
  try {
    const raw = localStorage.getItem(STORE);
    if (!raw) return empty;
    const read = JSON.parse(raw) as Partial<Triage>;
    // A new day starts an empty Done today; what was set aside stays set aside.
    return { ...empty, later: read.later ?? {}, cleared: read.cleared ?? {}, done: read.day === empty.day ? read.done ?? [] : [] };
  } catch {
    return empty;
  }
}

function save(next: Triage) {
  triage = next;
  try {
    localStorage.setItem(STORE, JSON.stringify(next));
  } catch {
    // Storage blocked: the triage lasts as long as this window.
  }
  triageChanged();
}

export const triageState = (): Triage => {
  triage ??= load();
  if (triage.day !== today()) triage = { ...triage, day: today(), done: [] };
  return triage;
};
export const onTriage = (l: () => void) => {
  listeners.add(l);
  if (listeners.size === 1) scheduleTriage();
  return () => {
    listeners.delete(l);
    if (listeners.size === 0) clearTimeout(dueTimer);
  };
};

export function recordDone(entry: DoneEntry) {
  const t = triageState();
  save({ ...t, done: [entry, ...t.done.filter((d) => d.key !== entry.key || d.what !== entry.what)] });
}

/* What Later is kept under. A held request by its own identity: the Inbox feed lists it as an item and the
   page as a member of its group, and both must find the same entry. */
export const heldKey = (agent: string | null | undefined, request: string) => `permission:${agent}:${request}`;
const requestKey = (item: InboxItemDTO) =>
  item.kind === "permission" && !item.chat && item.permission?.request_id ? heldKey(item.agent_id, item.permission.request_id) : null;
const triageKey = (item: InboxItemDTO) => requestKey(item) ?? itemKey(item);
/* Done on a request is recorded per request, so the feed's item and the page's held one agree; it lasts the day. */
const doneToday = (sig: string | undefined, now: number) => !!sig?.startsWith(`${today(now)}|`);

/* A group is set aside whole or not at all, as one answer covers all of it: one with a member not set aside
   comes back entire. `groups`: each held group's heldKeys. */
export function reopenGroups(groups: string[][], now = Date.now()) {
  const t = triageState();
  const deferred = (key: string) => (t.later[key]?.until ?? 0) > now || doneToday(t.cleared[key], now);
  const gone = new Set(groups.filter((keys) => keys.some(deferred) && !keys.every(deferred)).flat()
    .filter((key) => key in t.later || key in t.cleared));
  if (!gone.size) return;
  const kept = <T,>(entries: Record<string, T>) => Object.fromEntries(Object.entries(entries).filter(([key]) => !gone.has(key)));
  save({ ...t, later: kept(t.later), cleared: kept(t.cleared) });
}

export function setAside(row: Row, until: number, sig?: string) {
  const t = triageState();
  const later = { ...t.later };
  if (sig !== undefined) later[row.key] = { until, sig };
  else {
    for (const item of row.items) later[triageKey(item)] = { until, rowKey: row.key };
  }
  save({ ...t, later });
}

/* A permission prompt that left the inbox was answered: the next one under its key (a window prompt has no
   request id) starts neither set aside nor done. `inbox`: what the feed lists now. */
export function forgetAnswered(inbox: InboxItemDTO[]) {
  const t = triageState();
  const keep = new Set(inbox.map(triageKey));
  const gone = (key: string) => key.startsWith("permission:") && !keep.has(key);
  if (![...Object.keys(t.later), ...Object.keys(t.cleared)].some(gone)) return;
  const kept = <T,>(entries: Record<string, T>) => Object.fromEntries(Object.entries(entries).filter(([key]) => !gone(key)));
  save({ ...t, later: kept(t.later), cleared: kept(t.cleared) });
}

export function clearRow(row: Row) {
  const t = triageState();
  const cleared = { ...t.cleared };
  for (const item of row.items) {
    const request = requestKey(item);
    // The row's key after the day is what Put back looks for.
    if (request) cleared[request] = `${today()}|${row.key}`;
    else cleared[row.key] = clearedSig(row);
  }
  save({ ...t, cleared });
}

/* Put back: the row set aside or cleared comes back, and leaves Done today. */
export function putBack(key: string) {
  const t = triageState();
  const later = Object.fromEntries(Object.entries(t.later).filter(([item, entry]) => (entry.rowKey ?? item) !== key));
  const cleared = Object.fromEntries(Object.entries(t.cleared).filter(([item, sig]) => item !== key && sig.slice(sig.indexOf("|") + 1) !== key));
  save({ ...t, later, cleared, done: t.done.filter((d) => !(d.key === key && d.back)) });
}

/* A row the person set aside or cleared, as it reads now. */
export function hiddenByTriage(row: Row, now = Date.now()): boolean {
  const t = triageState();
  const later = t.later[row.key];
  // Older releases used the row key even for timed entries.
  if (later && (later.sig !== undefined ? later.sig === signoffSig(row) : now < later.until)) return true;
  return t.cleared[row.key] !== undefined && t.cleared[row.key] === clearedSig(row, now);
}

/* What a cleared row is recorded as. A permission is cleared for the day only: its request is still pending
   tomorrow and the agent still blocked, so the day in the record brings it back. */
export const clearedSig = (row: Row, now = Date.now()) => row.kind === "permission" ? `${today(now)}|${rowSig(row)}` : rowSig(row);

export function activeRows(items: InboxItemDTO[], part: Part, settled?: ReadonlyMap<string, string> | null, prefs?: ChatPrefs | null): Row[] {
  const now = Date.now();
  const { later, cleared } = triageState();
  const ready = items.filter((item) => {
    const request = requestKey(item);
    if (request && doneToday(cleared[request], now)) return false;
    const entry = later[triageKey(item)];
    return !entry || entry.sig !== undefined || now >= entry.until;
  });
  return rowsOf(ready, part, prefs).filter((row) => {
    const sig = settled?.get(row.key);
    return !hiddenByTriage(row, now) && (sig === undefined || sig !== clearedSig(row, now));
  });
}

/* Use the original set-aside key so a combined row can be brought back after its members change. */
export function laterRows(items: InboxItemDTO[], prefs?: ChatPrefs | null): { row: Row; key: string; until?: number }[] {
  const now = Date.now();
  const { later } = triageState();
  return [...rowsOf(items, "wait", prefs), ...rowsOf(items, "team", prefs)].flatMap((row) => {
    const entry = later[row.key];
    if (entry?.sig !== undefined && entry.sig === signoffSig(row)) return [{ row, key: row.key }];
    const groups = new Map<string, { row: Row; key: string; until: number }>();
    for (const item of row.items) {
      const key = triageKey(item);
      const scheduled = later[key] ?? entry;
      if (!scheduled || scheduled.sig !== undefined || scheduled.until <= now) continue;
      const groupKey = scheduled.rowKey ?? (later[key] ? key : row.key);
      const group = groups.get(groupKey);
      if (group) group.row.items.push(item);
      else groups.set(groupKey, { row: { ...row, items: [item] }, key: groupKey, until: scheduled.until });
    }
    return [...groups.values()];
  });
}

/* A sign-off row's progress: Later "when the last sign-off lands" lasts while it reads the same. */
export const signoffSig = (row: Row) => row.items.map((i) => `${i.signoff?.signed ?? ""}/${i.signoff?.required ?? ""}`).join(",");

/* The times Later offers, from now. */
export function laterTimes(now = Date.now()): { label: string; at: number; time: string }[] {
  const d = new Date(now);
  const clock = (t: number) => formatTime(new Date(t));
  const hour = now + 60 * 60 * 1000;
  const afternoon = new Date(d.getFullYear(), d.getMonth(), d.getDate(), 15).getTime();
  const morning = new Date(d.getFullYear(), d.getMonth(), d.getDate() + 1, 9).getTime();
  return [
    { label: "In an hour", at: hour, time: clock(hour) },
    ...(afternoon > hour ? [{ label: "This afternoon", at: afternoon, time: clock(afternoon) }] : []),
    { label: "Tomorrow morning", at: morning, time: clock(morning) },
  ];
}

/* Forget the day's triage (tests). */
export function resetTriage() {
  save({ day: today(), done: [], later: {}, cleared: {} });
}
