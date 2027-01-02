/* The Inbox as a queue you clear (design inbox-redesign.html, approved by the
   owner as is): what is stopped until the person acts comes first, under
   Needs you, and the first of those is open with its answer box; what
   the team did that stops nothing is under From the team. Every row is two
   lines (the thing itself over who did what) with its age and one action:
   Answer, Review, Open PR, Reply, Mark read, Open plan. One row is open at a
   time: it holds the answer box, a comment thread with its reply box, or a
   short preview, and the screen's one green action.

   Triage: Done (E) clears a row (on a row waiting on the person, today's
   Dismiss; on a team row, read and out of the way until it changes), Later
   (H) sets it aside until a time, Put back (U) brings back what was set
   aside or cleared here. J and K move the open row, Enter sends or opens.
   An acted-on row settles to one grey line where it stood, so nothing jumps;
   the day's lines live under Done today, folded away.

   Read state is the person's (the Library keeps it, POST /v1/inbox/read):
   an unread team row has a bolder title, and opening it, or Done,
   marks it read on every machine. */

import { useEffect, useLayoutEffect, useMemo, useReducer, useRef, useState, type FormEvent, type ReactNode, type RefObject } from "react";
import type { DaemonClient, LibraryPerson } from "../../api/client";
import { providerLabel } from "../../api/providers";
import { isNotice, offerOf, offerTargets, resetLine } from "../../components/ProviderSwitch/ProviderSwitch";
import { CHAT_CHANGED } from "../../api/events";
import type { OpenUrl } from "../../api/open";
import type { InboxItemDTO, PersonDTO, PlanThreadDTO, SharedDesignDTO } from "../../api/schema";
import { BrindleAvatar } from "../../components/BrindleAvatar";
import { CheckIcon, ChevronRightIcon, CloseIcon, FileIcon, GearIcon, LockIcon } from "../../components/icons";
import { OrgSwitchPrompt } from "../../components/OrgSwitchPrompt";
import { PersonAvatar } from "../../components/PersonAvatar";
import { StateMark } from "../../components/StateMark";
import { formatTime } from "../../lib/timeFormat";
import type { Route } from "../../routes";
import { libraryChanged } from "../../store/libraryReader";
import { displayName, teammateSub } from "../Session/Visuals/PlanCards";
import { isBrindleAuthor } from "../Session/Visuals/Mentions";
import { describeItem, dismissible, inboxLine, isPlan, itemDecision, itemKey, kindLabel, loginProvider, opensVisual, permissionLine, seenAt, seenKey, OWNERSHIP_KINDS, PLAN_CARD_KINDS, REVIEW_KINDS } from "./items";
import {
  TABS, TABS_FROM, activeRows, ageOf, clearRow, clearedSig, isChatOnly, isDocToReview, isNoticeRow, isOwnNextStep, isStopped, laterRows, laterTimes, onTriage, putBack, recordDone, rowSig, setAside, signoffSig,
  teamKeys, triageState, unread, type DoneEntry, type Part, type Row,
} from "./queue";
import { MediaBatch } from "./MediaBatch";
import { MediaOffer } from "./MediaOffer";
import { ItemActionLink, ItemLinks } from "./ItemLinks";
import { RelatedInfo } from "./RelatedInfo";
import { useInboxDraft, type InboxPlace } from "./inboxDrafts";
import { menuQuestion, QuestionMenu } from "./QuestionMenu";
import { InboxPreview } from "./InboxPreview";
import { InboxReviewSheet, OpenPr, itemControls, itemDetail } from "./rowActions";
import type { InboxActions } from "./useInboxActions";
import { chatPrefs } from "../../store/appUpdates";
import { chatAccountFresh, chatCreationFresh, verifiedChatAccount, type ChatAccount } from "../../store/chatAccount";
import { chatHintDismissed, dismissChatHint } from "../../store/storage";
import { useAppState, useStore } from "../../store/useStore";
import { ChatRows } from "./ChatRows";
import { QuietThreads } from "./QuietThreads";
import { WorkRequestRow } from "./WorkRequestRow";

/* What the queue reads about an item's agent, session and repo, and where it can go from a row. */
export interface QueueContext {
  who(item: InboxItemDTO): string | null;
  branch(item: InboxItemDTO): string | null;
  sessionTitle(item: InboxItemDTO): string | null;
  /* The repo for an inline action, and the linked session for a plan opened from the queue. */
  repo(item: InboxItemDTO): string | null;
  sessionRoot(item: InboxItemDTO): string | null;
  repoName(item: InboxItemDTO): string | null;
  /* The item's agent in its session (a visual decision: its reader); none until its session has loaded. */
  goTo(item: InboxItemDTO): (() => void) | undefined;
  /* Its session with Review & open PR over it. */
  review(item: InboxItemDTO): (() => void) | undefined;
  onNavigate?(route: Route): void;
  openUrl?: OpenUrl;
  /* Agents at work, and the sessions they are in, for the calm and all-clear lines. */
  working: { agents: number; sessions: number };
  /* What an opened permission row holds: the answers and their context (PermissionAsks.tsx). */
  permission(row: Row): ReactNode;
}

export interface InboxQueueProps {
  items: InboxItemDTO[];
  /* The first inbox has arrived: before it, the queue's places are drawn empty. */
  synced: boolean;
  /* Keys (seenKey) this page hasn't shown the person before. */
  fresh: Set<string>;
  actions: InboxActions;
  client: DaemonClient;
  refresh(): Promise<void>;
  ctx: QueueContext;
  workRequest?: string;
  place: InboxPlace;
  scrollRef: RefObject<HTMLDivElement | null>;
  /* The permission row (its key) the header's notice asked for: opened, focused, and kept under any tab. */
  visit?: { card: string } | null;
}

/* An agent's own wait: a square braid, its age orange past half an hour. */
const AGENT_KINDS = ["permission", "question","paused", "waiting", "handover", "provider_switch", "provider_switch_back", "plan_offer", "idle_stopped", "failed", "review", "merge_failed", "plan", "plan_paused", "plan_revision_requested", "visual", "proposed_checks", "sync_conflict"];
const PR_KINDS = ["pr_ready", "pr_failed", "pr_opened"];
const INLINE_MIN_WIDTH = 680;

/* A grey line where an acted-on row stood, until the person leaves the Inbox; `after` is the row that followed it. */
interface Line {
  key: string;
  place: string;
  /* The row as it read when acted on (queue.ts rowSig): the line stands for that, not for whatever comes next under the key. */
  sig: string;
  part: Section;
  entry: DoneEntry;
  meta: string | null;
  after: string | null;
  partial?: boolean;
  feedCleared?: boolean;
}

type Section = Part | "own";
const sectionOf = (row: Row): Section => isOwnNextStep(row) ? "own" : row.part;

// The first pending comment can change while the same document is still open.
const rowPlace = (row: Row) => row.kind === "shared_doc_comment" ? `thread:${row.items[0].doc ?? ""}` : row.key;
const rowSending = (row: Row, actions: InboxActions) =>
  actions.sending.some(({ item }) => row.items.some((source) => itemKey(source) === itemKey(item)));

const personName = (p: PersonDTO | null | undefined) => p?.name || "A teammate";
const senders = (row: Row) => [...new Map(row.items.flatMap(({ from_person }) => from_person ? [[from_person.sub, from_person] as const] : [])).values()];
const people = (row: Row) => senders(row).map(personName);
const joined = (parts: ReactNode[]) => parts.filter((p) => p !== null && p !== undefined && p !== false && p !== "").map((p, i) => <span key={i}>{i > 0 && <span className="iq-sep" />}{p}</span>);
const names = (list: string[]) => list.length <= 1 ? list.join("") : `${list.slice(0, -1).join(", ")} and ${list[list.length - 1]}`;

/* A plan opens in its reader; one part of it (part_ready, part_moved) in its Board card, at that part. */
function sharedDesignRoute(item: InboxItemDTO, ctx: QueueContext): Route {
  if (item.part) return { screen: "knowledge", view: "docs", card: String(item.doc ?? ""), part: item.part };
  return { screen: "shared-design", doc: String(item.doc ?? ""), title: item.detail ?? undefined, sessionRoot: ctx.sessionRoot(item) ?? undefined };
}

function decisionCount(item: InboxItemDTO) {
  return item.decision_count != null && <span data-decision-count={item.decision_count}>{item.decision_count} {item.decision_count === 1 ? "decision" : "decisions"}</span>;
}

const promptRow = (row: Row) => ["question", "waiting", "paused"].includes(row.kind);

/* A held push is headed by who wants it, its one session; the command under it says what. */
function pushOf(row: Row, ctx: QueueContext): string | null {
  const item = row.items[0];
  if (row.kind !== "permission" || !item.item_key || item.title == null) return null;
  const sessions = linkedSessions(row.items, ctx).map(ctx.sessionTitle).filter(Boolean);
  return sessions.length === 1 ? sessions[0] as string : null;
}

const PUSH_WORDS = " wants to push";

function titleOf(row: Row, ctx?: QueueContext): string {
  const push = ctx && pushOf(row, ctx);
  if (push) return push + PUSH_WORDS;
  if (promptRow(row)) return titleText(row);
  return inboxLine(titleText(row)) || kindLabel(row.items[0]);
}

const windowPrompt = (item: InboxItemDTO) => !!item.permission?.terminal || !item.permission?.choices?.length;
const CLOUDS: Record<string, string> = { aws: "AWS", gcloud: "Google Cloud", az: "Azure" };
const pushToMain =(code: string | null) => /^git push( [\w.-]+)? (main|master)$/.test(code ?? "");

/* Line 1: what the person is asked. */
function titleText(row: Row): string {
  const item = row.items[0];
  const n = row.items.length;
  const detail = item.detail?.trim();
  const from = item.from_person ? personName(item.from_person) : null;
  const who = item.worker_name || "agent";
  switch (row.kind) {
    case "question":
      return detail || describeItem(item);
    case "waiting":
      return `Answer the ${who}'s prompt`;
    case "paused":
      return detail || describeItem(item);
    case "permission": {
      // A held group arrives with the daemon's own question as its detail.
      if (item.item_key) return detail || "Allow this request?";
      if (windowPrompt(item)) return `Answer the ${who}'s prompt`;
      const line = permissionLine(item);
      // Only a command that is just that push: anything more is named in full.
      if (pushToMain(line.code)) return "Allow a push to main?";
      return line.code ? `Allow ${line.code}?` : line.lead ?? `Allow ${line.whole}?`;
    }
    case "credentials":
      return item.preflight?.kind === "key" ? item.preflight.title : `Sign in to ${providerLabel(loginProvider(item))} again`;
    // Its detail is the command that signs in again, which names the cloud.
    case "login": {
      const cli = /\b(aws|gcloud|az)\b/.exec(detail ?? "")?.[1];
      return `Sign in to ${cli ? CLOUDS[cli] : "your cloud"} again`;
    }
    case "failed":
      return `Restart the ${who}`;
    case "provider_switch":
    case "provider_switch_back": {
      if (isNotice(item)) return describeItem(item);
      const offer = offerOf(item);
      return `Move this work ${offer.kind === "back" ? "back " : ""}to ${offerTargets(offer)}?`;
    }
    case "setup":
      return item.fix === "codex_hook_trust" ? "Let Codex trust brindle's hook" : describeItem(item);
    case "review":
      return item.title ? `Review the ${item.title} branch` : describeItem(item);
    case "merge_failed":
      return !item.title ? describeItem(item)
        : /conflict/i.test(item.reason) ? `Fix the conflict in the ${item.title} branch` : `Fix the failed merge of the ${item.title} branch`;
    case "plan_offer":
      return "Plan this before building?";
    case "plan_paused":
      return "Approve the new draft to resume";
    case "plan_revision_requested":
      return item.title ? `Change ${item.title} while it's being built?` : describeItem(item);
    case "job_incident":
      return item.title ? `Check the failing ${inboxLine(item.title, 60)}` : "Check the failing job";
    case "proposed_checks":
      return "Pick which checks brindle runs";
    case "sync_conflict":
      return "Sync the session branch with GitHub";
    case "idle_stopped":
      return "An idle worker was stopped";
    case "plan_ship_ready":
      return item.title ? `Ship ${item.title}?` : "Ready to ship?";
    case "review_requested":
      return n > 1 ? `${n} plans from ${personName(item.from_person)}` : item.detail ? `Approve ${from ? `${from}'s ` : ""}${item.detail}` : "Approve plan";
    case "changes_requested":
      return from ? `${from} wants changes to your plan` : item.detail || "Plan";
    case "signed_off":
    case "signoff_progress":
      return from ? `${from} signed off on ${item.detail || "a plan"}` : item.detail || "Plan";
    case "shared_doc_comment":
      return `${names(people(row)) || "A teammate"} commented on ${item.detail || "a plan"}`;
    case "plan_taken":
      return from ? `${from} took ${item.detail || "your plan"}` : item.detail || "Plan";
    case "plan_released":
      return from ? `${from} released ${item.detail || "a plan"}` : item.detail || "Plan";
    case "plan_assigned":
    case "part_ready":
      return `Start your part of ${item.detail || "a plan"}`;
    case "access_requested":
      return from ? `Give ${from} access to ${item.detail || "a plan"}?` : item.detail || "Plan";
    case "org_notice":
      return n > 1 ? `${n} notices from your ${item.detail || "admin"}` : item.reason;
    case "media_batch":
    case "media_digest":
    case "media_offer":
    case "media_hosting_interest":
    case "media_post_blocked":
      return item.reason;
    case "shared_with_you":
      if (n > 1) return `${from ?? "A teammate"} shared ${n} plans with you`;
      return item.detail || "Plan";
    case "plan_moved":
    case "plan_admin_released":
    case "plan_as_built":
    case "plan_updated":
    case "part_moved":
      return item.detail || "Plan";
    case "pr_ready":
      return detail ? `Open the pull request for ${detail}` : describeItem(item);
    case "pr_failed":
      return item.title ? `Fix the pull request for ${item.title}` : "Fix the pull request";
    case "pr_opened":
      return detail ? `Pull request opened for ${detail}` : item.reason;
    case "github_review":
      return item.from_name ? `Review ${item.from_name}'s pull request` : detail || item.reason;
    default:
      return opensVisual(item) && item.detail ? item.detail : describeItem(item);
  }
}

const Braid = () => (
  <svg className="braid" viewBox="1.2 5.6 29.6 20.8" fill="none" stroke="currentColor" strokeWidth="3" strokeLinecap="round" aria-hidden="true">
    <path d="M9 16H23" /><path d="M8 16C11 16 11.5 7.5 16 7.5C20.5 7.5 21 16 24 16" /><path d="M8 16C11 16 11.5 24.5 16 24.5C20.5 24.5 21 16 24 16" />
    <path strokeWidth="4.8" d="M3.8 16H9" /><path strokeWidth="4.8" d="M23 16H28.2" />
  </svg>
);
const line = (d: ReactNode) => <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.6" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">{d}</svg>;
const PrGlyph = () => line(<><circle cx="7" cy="6" r="2.2" /><circle cx="7" cy="18" r="2.2" /><circle cx="17" cy="18" r="2.2" /><path d="M7 8.2v7.6M17 15.8V11a4 4 0 0 0-4-4h-2.5" /></>);
const Shield = () => line(<path d="M12 3.5l7 2.5v5.5c0 4.4-2.9 7.6-7 9-4.1-1.4-7-4.6-7-9V6z" />);

/* Colour only for state: people are round, agents and system rows square. */
function Avatar({ row, isRoot }: { row: Row; isRoot: boolean }) {
  const who = senders(row);
  if (isRoot && AGENT_KINDS.includes(row.kind)) return <span className="iq-av bg-transparent! shadow-none!" data-av="agent"><BrindleAvatar /></span>;
  if (AGENT_KINDS.includes(row.kind)) return <span className="iq-av sq" data-av="agent"><Braid /></span>;
  if (PR_KINDS.includes(row.kind) || row.kind === "github_review") return <span className="iq-av sq" data-av="pr"><PrGlyph /></span>;
  if (row.kind === "org_notice" || row.kind === "org_blocked") return <span className="iq-av sq" data-av="org"><Shield /></span>;
  if (row.kind === "credentials" || row.kind === "login") return <span className="iq-av sq"><LockIcon /></span>;
  if (row.kind === "setup") return <span className="iq-av sq"><GearIcon /></span>;
  if (who.length >= 2) return <span className="iq-av pair" data-av="pair">
    {who.slice(0, 2).map((p) => <PersonAvatar key={p.sub} name={personName(p)} sub={p.sub} appearance={{ className: "iq-pair-person" }} />)}
  </span>;
  if (who.length === 1) return <PersonAvatar name={personName(who[0])} sub={who[0].sub} data-av="person" appearance={{ className: "iq-av" }} />;
  if (row.kind === "doc" || REVIEW_KINDS.includes(row.kind)) return <span className="iq-av sq"><FileIcon /></span>;
  return <span className="iq-av sq"><Braid /></span>;
}

function Pips({ signed, required }: { signed: number; required: number }) {
  return <span className="iq-pips" data-testid="signoff-pips" data-signed={signed} data-required={required} aria-hidden="true">
    {Array.from({ length: Math.max(required, 0) }, (_, i) => <i key={i} className={i < signed ? "on" : ""} />)}
  </span>;
}

function prFacts(item: InboxItemDTO): ReactNode[] {
  return [item.file_count != null && <span data-file-count={item.file_count}>{item.file_count} {item.file_count === 1 ? "file" : "files"}</span>,
    item.checks_state && <span data-checks={item.checks_state} className={item.checks_state === "passed" ? "iq-ok" : item.checks_state === "failed" ? "iq-wait" : undefined}>checks {item.checks_state}</span>];
}

/* A plan changing hands (inbox_team.OWNERSHIP): who did it, and to whom when it moved. */
const OWNERSHIP_DID: Record<string, string> = {
  plan_taken: "took your plan",
  plan_released: "released the plan",
  plan_assigned: "assigned it to you",
  plan_moved: "moved it to",
  plan_admin_released: "released it as an admin",
  plan_as_built: "updated it to match the code",
  plan_updated: "updated the plan",
  part_ready: "finished what a part was waiting on, so it can start",
  part_moved: "moved your part",
};

function ownershipMeta(item: InboxItemDTO): ReactNode[] {
  return [<span data-ownership-by={item.from_person?.sub}><b>{personName(item.from_person)}</b> {OWNERSHIP_DID[item.kind]}
    {item.kind === "plan_moved" && item.to_person && <> <b data-ownership-to={item.to_person.sub}>{personName(item.to_person)}</b></>}</span>,
    item.kind === "plan_admin_released" && item.excerpt && <span data-ownership-reason>“{item.excerpt}”</span>];
}

/* What was done against what the plan needs: its split's cards merged, of all. */
const mergedOf = (item: InboxItemDTO) => item.total != null
  && <span data-merged={item.merged ?? 0} data-total={item.total}>{item.merged ?? 0} of {item.total} merged</span>;

/* Line 2: the session, what it is about, and what is waiting (orange only while something is stopped). */
function metaOf(row: Row, ctx: QueueContext, open: boolean): ReactNode[] {
  const item = row.items[0];
  if (OWNERSHIP_KINDS.includes(row.kind)) return ownershipMeta(item);
  const sessions = row.part === "team" || row.kind === "org_notice" || row.kind === "review_requested" ? []
    : linkedSessions(row.items, ctx).map(ctx.sessionTitle).filter(Boolean);
  // A push's headline already names its session. Under another permission's title a bare name reads as more of it.
  const label = row.kind === "permission" ? (sessions.length > 1 ? "Sessions: " : "Session: ") : "";
  // A closed push row says what it pushes; open, its card does.
  const command = !open && row.kind === "permission" && item.item_key && item.title;
  return [command && <code className="font-mono">{command}</code>,
    sessions.length > 0 && !pushOf(row, ctx) && <>{label}<b>{sessions.join(", ")}</b></>, ...aboutOf(row, ctx), waitingOf(row, ctx)];
}

function waitingOf(row: Row, ctx: QueueContext): ReactNode {
  if (row.part !== "wait") return null;
  if (isOwnNextStep(row)) return "ready when you are";
  if (!row.items.some(isStopped)) return null;
  const agents = new Set(row.items.map((i) => i.agent_id)).size;
  const held = Math.max(0, ...row.items.map((i) => i.held_tasks ?? 0));
  const who = ctx.who(row.items[0]);
  const text = row.kind === "paused" ? "everything is paused"
    : row.kind === "login" ? "work is paused"
    : held > 1 ? `${held} ${row.kind === "permission" ? "workers" : "tasks"} are waiting`
    : agents > 1 ? `${agents} workers are waiting`
    // A role takes "the" (the developer); brindle and a branch's name don't.
    : row.items[0].worker_name ? `the ${who} is waiting` : who ? `${who} is waiting` : "waiting for you";
  return <span className="iq-wait">{text}</span>;
}

function aboutOf(row: Row, ctx: QueueContext): ReactNode[] {
  const item = row.items[0];
  const branch = ctx.branch(item);
  switch (row.kind) {
    case "question":
    case "paused":
      return [];
    case "waiting":
      return [item.detail && inboxLine(item.detail, 80)];
    case "permission": {
      if (item.item_key) return [row.items.length > 1 && `${row.items.length} requests`];
      const line = permissionLine(item);
      // A window's prompt is shown by its command where it names one.
      return [windowPrompt(item) ? inboxLine(/^\$ .*/m.exec(line.whole)?.[0] ?? line.whole, 80) : pushToMain(line.code) && line.code];
    }
    case "review_requested":
      return [<b>{personName(item.from_person)}</b>, ...(row.items.length > 1
        ? row.items.map((i) => <>{i.detail || "Plan"} {decisionCount(i)}</>) : [decisionCount(item)])];
    case "shared_with_you":
      return row.items.length > 1 ? row.items.map((i) => i.detail || "Plan")
        : [<><b>{personName(item.from_person)}</b> shared this plan with you</>];
    case "plan_approved":
      return [<><b>{personName(item.from_person)}</b> approved</>, <span data-plan-version={item.plan_version ?? undefined}>Version {item.plan_version}</span>];
    case "plan_revision_requested":
      return [<span data-plan-version={item.plan_version ?? undefined}>Version {item.plan_version}</span>, item.detail && inboxLine(item.detail, 160)];
    case "plan_ship_ready":
      return [<b>Ready to ship?</b>, mergedOf(item)];
    case "plan_compare":
    case "plan_compared":
      return [<span data-plan-version={item.plan_version ?? undefined}>Version {item.plan_version}</span>, describeItem(item)];
    case "access_requested":
      return [<><b>{personName(item.from_person)}</b> asked to {item.access_role}</>];
    case "signoff_progress": {
      const s = item.signoff;
      const waiting = (s?.waiting ?? []).map(personName);
      return [<>{s && <Pips signed={s.signed} required={s.required} />}<b>{describeItem(item)}</b></>,
        item.from_person && `${personName(item.from_person)} approved`, waiting.length > 0 && `waiting on ${names(waiting)}`];
    }
    case "shared_doc_comment": {
      const n = row.items.length;
      const said = n > 1 ? `${n} threads` : item.reason === "Commented" ? "1 new comment" : item.reason === "Suggested" ? "a suggestion" : item.reason.replace(/comments$/, "new comments");
      return [<>{people(row).map((p, i, all) => <span key={p}>{i > 0 && (i === all.length - 1 ? " and " : ", ")}<b>{p}</b></span>)}</>, said, item.excerpt && `“${item.excerpt}”`];
    }
    case "org_notice":
      return row.items.length > 1 ? row.items.map((i) => <>{i.reason}{i.from_name && <span data-notice-sender> · {i.from_name}</span>}</>) : [<>From <b>your {item.detail || "admin"}</b></>, item.from_name && <span data-notice-sender>{item.from_name}</span>];
    case "provider_update":
    case "local_model_running":
      return [item.detail];
    case "media_digest":
    case "media_hosting_interest":
    case "media_post_blocked":
      return [];
    case "media_offer":
      return ["Encore", item.media_offer?.handle];
    case "pr_ready":
      return [item.checks_state === "running" ? <b>Preparing PR</b> : <><b>PR ready</b> to open</>, ...prFacts(item)];
    case "pr_opened":
    case "pr_failed":
      return [row.kind === "pr_opened" ? <b>{item.reason}</b> : describeItem(item), ctx.repoName(item), ...prFacts(item)];
    case "github_review":
      return [item.from_name ? <><b>{item.from_name}</b> asked for your review</> : <b>{item.reason}</b>, item.repository];
    case "changes_requested":
    case "signed_off":
      return [item.detail, item.kind === "changes_requested" && item.excerpt && `“${item.excerpt}”`];
    case "setup":
      // What stops working without it.
      return item.fix === "codex_hook_trust" ? [item.reason] : ["brindle on this computer", kindLabel(item)];
    // The sessions say it all.
    case "credentials":
    case "login":
    case "plan_paused":
      return [];
    case "provider_switch":
    case "provider_switch_back": {
      if (isNotice(item)) return [];
      const offer = offerOf(item);
      return [offer.kind === "back" ? `${offerTargets(offer)} has quota again` : resetLine(offer)];
    }
    case "org_blocked":
      return ["set by your organization"];
    case "plan_offer":
      return [item.plan_offer && `${item.plan_offer.workers} workers`];
    case "failed":
    case "merge_failed":
    case "job_incident":
      return [inboxLine(item.detail || item.reason, 80)];
    case "idle_stopped":
    case "sync_conflict":
      return [];
    case "proposed_checks":
      return [ctx.repoName(item)];
    default:
      return [branch && <span className="mono">{branch}</span>, kindLabel(item)];
  }
}

export function InboxQueue({ items, synced, fresh, actions, client, refresh, ctx, workRequest, place, scrollRef, visit }: InboxQueueProps) {
  const store = useStore();
  const chat = useAppState((s) => s.chat);
  const { org, me, gen, on } = chat;
  const waitingForChatInbox = useAppState((s) => !s.chatInboxSynced && !s.error && s.account?.signed_in !== false
    && (s.chat.stateRead === "pending" || (s.chat.stateRead === "ready" && s.chat.on
      && (s.chat.link === "live" || s.chat.link === "connecting"))));
  const account = useMemo(() => verifiedChatAccount({ org, me, gen, on }), [org, me, gen, on]);
  const [members, setMembers] = useState<{ client: DaemonClient; people: LibraryPerson[] } | null>(null);
  useEffect(() => {
    let active = true;
    client.libraryPeople().then((got) => { if (active) setMembers({ client, people: got.people }); }, () => {});
    return () => { active = false; };
  }, [client]);
  const pageItems = items.filter((item) => !isChatOnly(item));
  const [chatNames, setChatNames] = useState<{ client: DaemonClient; account: ChatAccount; names: Map<string, string> } | null>(null);
  const hasChatSenders = pageItems.some((item) => item.chat?.org === org && !!item.chat?.sender?.sub);
  useEffect(() => {
    if (!account || !hasChatSenders) return;
    let active = true;
    client.chatPeople("", undefined, account).then(({ people }) => {
      if (!active || !chatAccountFresh(store.getState().chat, account)) return;
      const names = new Map<string, string>();
      for (const person of people) {
        if (person.kind === "person" && person.sub && person.name?.trim()) names.set(person.sub, person.name.trim());
      }
      setChatNames({ client, account, names });
    }, () => {});
    return () => { active = false; };
  }, [account, client, hasChatSenders, store]);
  const knownNames = chatNames?.client === client && chatAccountFresh(chat, chatNames.account) ? chatNames.names : undefined;
  const unmarkedRequests = JSON.stringify(items.flatMap((item) => {
    const row = item.chat;
    return item.kind === "chat_work_request" && row?.request && row.org === org && !row.via && !row.offer
      && (row.sender?.kind ?? row.sender_kind ?? "person") === "person" ? [[row.request, row.waiting === true]] : [];
  }).sort());
  const [listedOffers, setListedOffers] = useState<{ client: DaemonClient; account: ChatAccount; ids: Set<string> }>();
  useEffect(() => {
    if (!account || unmarkedRequests === "[]") return;
    const candidates = new Map<string, boolean>(JSON.parse(unmarkedRequests));
    const open = [...candidates.values()].every(Boolean);
    let generation = 0;
    const read = async () => {
      // A feed can omit the offer marker. Identify these rows from one assignee
      // listing, keeping individual reads for the cards the person opens.
      const current = ++generation;
      const missing = new Set(candidates.keys());
      const ids = new Set<string>();
      let cursor: string | undefined;
      do {
        const page = await client.chatRequests({ role: "assignee", open, cursor }, account);
        if (current !== generation || !chatAccountFresh(store.getState().chat, account)) return;
        for (const request of page.requests) {
          if (missing.delete(request.request) && request.offer === "plan" && !request.via) ids.add(request.request);
        }
        const next = page.more && page.cursor ? page.cursor : undefined;
        if (next === cursor) break;
        cursor = next;
      } while (cursor && missing.size);
      setListedOffers({ client, account, ids });
    };
    const reread = () => { void read().catch(() => undefined); };
    const unsubscribe = client.onBus((event) => {
      const { org, what, request } = event.payload;
      if (event.kind === "resnapshot" || (event.kind === CHAT_CHANGED && org === account.org && what === "request"
        && (typeof request !== "string" || candidates.has(request)))) reread();
    });
    reread();
    return () => { generation++; unsubscribe(); };
  }, [account, client, store, unmarkedRequests]);
  const offerIds = listedOffers?.client === client && chatAccountFresh(chat, listedOffers.account) ? listedOffers.ids : undefined;
  const directory = members?.client === client ? members.people : [];
  const namedPerson = (person: PersonDTO | null | undefined) => {
    if (!person) return person;
    const member = directory.find((p) => p.sub === person.sub);
    return { ...person, name: displayName(member && { ...member, email: null }) || (person.name !== "A teammate" && person.name) || member?.email || null };
  };
  const sender = (item: InboxItemDTO) => {
    const sub = item.chat?.sender?.sub;
    if (!item.chat || !sub) return namedPerson(item.from_person);
    const member = directory.find((p) => p.sub === sub);
    const name = (item.chat.org === org && knownNames?.get(sub)) || displayName(member && { ...member, email: null }) || item.from_person?.name;
    return { sub, name: name === "A teammate" ? null : name };
  };
  const withNames = (row: Row): Row => ({
    ...row,
    items: row.items.map((item) => ({ ...item, from_person: sender(item), to_person: namedPerson(item.to_person),
      signoff: item.signoff && { ...item.signoff, waiting: item.signoff.waiting?.map((person) => namedPerson(person)!) } })),
  });
  const [, redraw] = useReducer((n: number) => n + 1, 0);
  useEffect(() => onTriage(redraw), []);
  const [tab, setTab] = useState(workRequest ? "all" : place.tab);
  /* Until the person chooses a row, start with stopped work if there is any. */
  const [openKey, setOpenKey] = useState<string | null | undefined>(undefined);
  // Opening a PR can remove its row before the person has followed the link.
  const [reviewRoot, setReviewRoot] = useState<string | null>(null);
  const [lines, setLines] = useState<Line[]>([]);
  const [menu, setMenu] = useState<string | null>(null);
  const [allDone, setAllDone] = useState(false);
  const [allDocs, setAllDocs] = useState(false);
  const [allReady, setAllReady] = useState(false);
  const [teamExpanded, setTeamExpanded] = useState(place.teamExpanded);
  const [threadsExpanded, setThreadsExpanded] = useState(place.threadsExpanded);
  const container = useRef<HTMLDivElement>(null);
  const keyboardFocus = useRef<string>(undefined);
  const [stacked, setStacked] = useState(true);
  useLayoutEffect(() => {
    // Measure the available width outside .iq, which caps the line length at 920px.
    const node = container.current?.parentElement;
    if (!node || typeof ResizeObserver === "undefined") return;
    setStacked(node.clientWidth < INLINE_MIN_WIDTH);
    const observer = new ResizeObserver(([entry]) => {
      setStacked(entry.contentRect.width < INLINE_MIN_WIDTH);
    });
    observer.observe(node);
    return () => observer.disconnect();
  }, [synced]);
  const total = pageItems.length;
  const hasMedia = pageItems.some((item) => item.product === "media");
  const tabs = total > TABS_FROM || hasMedia;
  const activeTab = tab === "media" && !hasMedia ? "all" : tab;
  const kinds = tabs && activeTab !== "all" ? TABS.find((t) => t.key === activeTab)?.kinds ?? null : null;
  /* A grey line stands in for its row only while the row reads as it did when acted on: a new question from the
     same agent, a thread with new comments, is a row again (a line set aside defers to Later's own clock). */
  const settledRows = useMemo(() => new Map(lines.filter((l) =>
    !l.partial && l.entry.what !== "Set aside").map((l) => [l.key, l.sig])), [lines]);
  const prefs = useAppState(chatPrefs);
  // A feed update can remove the open request before its act response arrives.
  const [heldWork, setHeldWork] = useState<{ client: DaemonClient; account: ChatAccount; row: Row; rejoins: typeof chat.rejoins; completed: boolean } | null>(null);
  const heldConv = heldWork?.row.items[0].chat?.conv;
  const heldItem = heldWork && heldWork.client === client && heldWork.row.key === openKey && heldConv
    && chatAccountFresh(chat, heldWork.account) && chatCreationFresh(chat, heldWork.rejoins, heldConv)
    ? heldWork.row.items[0] : null;
  let queueItems = pageItems;
  if (heldItem) {
    const heldChat = heldItem.chat;
    if (heldWork?.completed && heldChat) {
      // A completed offer can stay open under From the team even before the feed has its settled row.
      if (!pageItems.some((item) => itemKey(item) === openKey)) {
        queueItems = [...pageItems, { ...heldItem, inbox_group: "from_team", chat: { ...heldChat, offer: "plan", waiting: false }, read: true }];
      }
    } else {
      queueItems = [...pageItems.filter((item) => itemKey(item) !== openKey), heldItem];
    }
  }
  const [hint, setHint] = useState(() => !chatHintDismissed());
  const namedRequest = (row: Row) => !!workRequest && row.kind === "chat_work_request" && row.items[0].chat?.request === workRequest;
  const byKind = (row: Row) => !kinds || kinds.includes(row.kind) || row.key === visit?.card;
  const waitRows = activeRows(queueItems, "wait", settledRows, prefs).filter(byKind).map(withNames);
  const teamRows = activeRows(queueItems, "team", settledRows, prefs).filter(byKind).map(withNames);
  // A pending answer keeps the position captured when it was sent, even if
  // the feed temporarily drops its item and its first-seen timestamp is lost.
  for (const { item, before, after } of actions.sending) {
    const at = waitRows.findIndex((row) => row.items.some((source) => itemKey(source) === itemKey(item)));
    if (at < 0) continue;
    const [row] = waitRows.splice(at, 1);
    const contains = (candidate: Row, key: string) => candidate.items.some((source) => itemKey(source) === key);
    const following = after.find((key) => waitRows.some((candidate) => contains(candidate, key)));
    const previous = before.find((key) => waitRows.some((candidate) => contains(candidate, key)));
    const destination = following ? waitRows.findIndex((candidate) => contains(candidate, following))
      : previous ? waitRows.findIndex((candidate) => contains(candidate, previous)) + 1 : Math.min(at, waitRows.length);
    waitRows.splice(destination, 0, row);
  }
  const anyChat = [...waitRows, ...teamRows].some((r) => r.items.some((i) => i.chat));
  // A switch-back row is news only once the switch is done; a live offer still asks.
  const fyi = [...waitRows, ...teamRows].filter(isNoticeRow);
  const docs = waitRows.filter(isDocToReview)
    .sort((a, b) => seenAt(b.items[0]) - seenAt(a.items[0]));
  const waitingRows = waitRows.filter((row) => sectionOf(row) === "wait" && !docs.includes(row) && !fyi.includes(row));
  const newsRows = teamRows.filter((row) => sectionOf(row) === "team" && !fyi.includes(row));
  const threadRows = newsRows.filter((row) => row.kind === "chat_thread_reply");
  const otherNews = newsRows.filter((row) => row.kind !== "chat_thread_reply");
  const ownRows = [...waitRows, ...teamRows].filter((row) => sectionOf(row) === "own");
  const visibleOwn = allReady ? ownRows : ownRows.slice(0, Math.max(0, 9 - waitingRows.length));
  const order = [...waitingRows, ...visibleOwn, ...(teamExpanded ? otherNews : []), ...(threadsExpanded ? threadRows : []), ...(allDone ? fyi : [])];
  const visibleOrder = useRef(order);
  useLayoutEffect(() => { visibleOrder.current = order; }, [order]);
  useLayoutEffect(() => {
    if (keyboardFocus.current === undefined) return;
    const row = [...(container.current?.querySelectorAll<HTMLElement>("[data-open][data-key]") ?? [])]
      .find((node) => node.dataset.key === keyboardFocus.current);
    keyboardFocus.current = undefined;
    row?.querySelector<HTMLElement>("[data-row-trigger]")?.focus();
  }, [openKey]);
  useLayoutEffect(() => {
    place.teamExpanded = teamExpanded;
    place.threadsExpanded = threadsExpanded;
  }, [place, teamExpanded, threadsExpanded]);
  // The row open before a visit stays open through it (its editor keeps its place), and takes the keys back after.
  const beforeVisit = useRef<string | null | undefined>(undefined);
  useLayoutEffect(() => {
    if (visit) {
      if (beforeVisit.current === undefined) beforeVisit.current = openKey ?? null;
      setOpenKey(visit.card);
    } else if (beforeVisit.current !== undefined) {
      setOpenKey(beforeVisit.current);
      beforeVisit.current = undefined;
    }
  }, [visit]);
  useLayoutEffect(() => {
    if (!visit || openKey !== visit.card) return;
    const card = [...(container.current?.querySelectorAll<HTMLElement>("[data-open][data-key]") ?? [])]
      .find((node) => node.dataset.key === visit.card)?.querySelector<HTMLElement>("[data-testid=permission-card]");
    card?.focus({ preventScroll: true });
    card?.scrollIntoView?.({ block: "nearest" });
  }, [visit, openKey]);
  // A row that is back drops its line.
  const rowKeys = new Set(order.map((r) => r.key));
  const drawnLines = lines.filter((l) => l.partial || !rowKeys.has(l.key));

  useEffect(() => {
    if (!synced || waitingForChatInbox || openKey !== undefined) return;
    const returning = [...waitRows, ...teamRows].find(namedRequest);
    if (returning?.part === "team") setTeamExpanded(true);
    const request = waitRows.find((row) => row.kind === "chat_work_request" && row.items[0].chat?.request);
    const remembered = order.find((row) => rowPlace(row) === place.row);
    const following = place.after.find((key) => order.some((row) => rowPlace(row) === key));
    const firstWaiting = waitingRows[0];
    const stopped = firstWaiting?.items.some(isStopped) ? firstWaiting : undefined;
    const row = returning || remembered || order.find((row) => rowPlace(row) === following) ||
      stopped || request || firstWaiting || ownRows.find((row) => row.part === "wait");
    const first = row ? rowPlace(row) : null;
    setOpenKey((current) => current === undefined ? first : current);
  }, [synced, waitingForChatInbox, openKey, order, teamRows, waitRows, waitingRows, ownRows, workRequest, place]);

  const restoring = useRef(true);
  useLayoutEffect(() => {
    if (!synced || waitingForChatInbox || openKey === undefined) return;
    place.tab = tab;
    if (restoring.current && scrollRef.current) {
      scrollRef.current.scrollTop = !workRequest || place.row === openKey ? place.scroll : 0;
      restoring.current = false;
    }
    const at = order.findIndex((row) => rowPlace(row) === openKey);
    if (openKey === null || at >= 0) {
      place.row = openKey ?? undefined;
      place.after = at >= 0 ? order.slice(at + 1).map(rowPlace) : [];
    }
  }, [openKey, order, place, scrollRef, synced, tab, waitingForChatInbox, workRequest]);

  /* Read for this person in the Library; false, with the reason on the row, when the Library didn't take it. */
  const markRowsRead = (rows: Row[]): Promise<boolean> => {
    const keys = rows.flatMap(teamKeys);
    if (keys.length === 0) return Promise.resolve(true);
    // Unfollow can finish before the UI learns of a daemon account switch. Keep the
    // verified person from this render on the read, including Show, Open and bulk reads.
    const chatItems = rows.flatMap((row) => row.items).filter((item) => item.chat);
    const actor = chatItems.length ? account : null;
    if (chatItems.length && (!actor || chatItems.some((item) => item.chat?.org !== actor.org))) return Promise.resolve(false);
    const fresh = () => !actor || chatAccountFresh(store.getState().chat, actor);
    if (!fresh()) return Promise.resolve(false);
    for (const row of rows) for (const item of row.items) actions.dismiss(itemKey(item));
    return client.markInboxRead(keys, actor?.sub).then(() => {
      if (!fresh()) return false;
      void refresh();
      return true;
    }, (e: unknown) => {
      if (!fresh()) return false;
      actions.report(rows[0].items[0], e instanceof Error ? e.message : String(e));
      return false;
    });
  };
  const markRead = (row: Row) => markRowsRead([row]);

  /* The row settles to its grey line where it stood; an open row hands the open to the row after it. */
  const settle = (row: Row, entry: Omit<DoneEntry, "key" | "at">, meta: string | null = null, replied?: InboxItemDTO) => {
    const current = visibleOrder.current;
    const place = rowPlace(row);
    const shown = current.find((r) => rowPlace(r) === place);
    const partial = !!replied && !!shown?.items.some((item) =>
      itemKey(item) !== itemKey(replied) || itemDecision(item) !== itemDecision(replied));
    const replaced = !replied && shown && rowSig(shown) !== rowSig(row);
    const basis = shown ? current : order;
    const at = basis.findIndex((r) => rowPlace(r) === place);
    const stillVisible = (key: string) => current.some((visible) => rowPlace(visible) === key);
    const after = partial ? place : basis.slice(at + 1).map(rowPlace).find(stillVisible) ?? null;
    const next = after ?? basis.slice(0, at).reverse().map(rowPlace).find(stillVisible) ??
      current.map(rowPlace).find((key) => key !== place) ?? null;
    const key = replied ? itemKey(replied) : row.key;
    const done: DoneEntry = { ...entry, key, at: Date.now() };
    recordDone(done);
    setLines((ls) => [...ls.filter((l) => l.key !== key), {
      key, place, sig: clearedSig(row), part: sectionOf(row), entry: done, meta, after, partial,
    }]);
    if (!replaced) setOpenKey((k) => (k === place ? next : k));
    setMenu((key) => key === place ? null : key);
  };

  /* A team row's Done waiting for the Library, by row: a second press waits on the first, and a later triage
     (Put back, Later) takes its place, so a late answer no longer clears the row. (A waiting row's dismissals
     are deduplicated by useInboxActions.) */
  const pending = useRef(new Map<string, object>());
  const [doing, setDoing] = useState<ReadonlySet<string>>(new Set());
  const supersede = (key: string) => {
    if (!pending.current.delete(key)) return;
    setDoing((d) => new Set([...d].filter((k) => k !== key)));
  };

  const done = (row: Row) => {
    if (row.items.some((i) => actions.busy.has(itemKey(i)))) return;
    const title = titleOf(row, ctx);
    if (row.kind === "permission") {
      // Hidden here only: the request is neither answered nor dismissed, so Put back still finds it.
      clearRow(row);
      settle(row, { what: "Done", text: title, where: ctx.sessionTitle(row.items[0]) ?? "", back: true });
      return;
    }
    if (row.part === "team" && row.kind !== "media_hosting_interest") {
      if (pending.current.has(row.key)) return;
      const token = {};
      pending.current.set(row.key, token);
      setDoing((d) => new Set(d).add(row.key));
      // Cleared only once the Library has it read; refused, the row stays with the reason.
      void markRead(row).then((ok) => {
        if (pending.current.get(row.key) !== token) return;
        supersede(row.key);
        if (!ok) return;
        clearRow(row);
        settle(row, { what: "Done", text: title, where: "", back: true });
      });
      return;
    }
    // A row of several items settles once every dismissal is taken; one refused keeps its item, and its reason, in the row.
    let waiting = row.items.length;
    let refused = false;
    for (const item of row.items) {
      const pr = PR_KINDS.includes(item.kind);
      actions.run(item, pr ? "pr-not-now" : "dismiss", pr || item.kind === "doc" ? {} : { item }, (ok) => {
        refused ||= !ok;
        if (--waiting === 0 && !refused) settle(row, { what: "Done", text: title, where: ctx.sessionTitle(item) ?? "", back: false });
      });
    }
  };

  const later = (row: Row, until: number, sig?: string) => {
    const entries = store.getState().inboxActions;
    if (row.items.some((item) => {
      const entry = entries.get(itemKey(item));
      return entry?.phase === "pending" && !!entry.editor;
    })) return;
    supersede(row.key);
    setAside(row, until, sig);
    settle(row, { what: "Set aside", text: titleOf(row, ctx), where: ctx.sessionTitle(row.items[0]) ?? ctx.repoName(row.items[0]) ?? "", back: true });
  };

  const back = (key: string) => {
    supersede(key);
    putBack(key);
    setLines((ls) => ls.filter((l) => l.key !== key));
    const item = items.find((item) => itemKey(item) === key);
    setOpenKey(lines.find((line) => line.key === key)?.place ??
      (item?.kind === "shared_doc_comment" ? `thread:${item.doc ?? ""}` : key));
    setMenu(null);
  };

  const toggle = (row: Row) => {
    const place = rowPlace(row);
    const opening = openKey !== place;
    setHeldWork(null);
    setOpenKey(opening ? place : null);
    setMenu(null);
    if (opening && row.kind !== "chat_thread_reply" &&
      (row.part === "team" || row.kind === "review_requested" || row.items[0].chat) && unread(row)) void markRead(row);
  };

  /* The keyboard: J/K move, E done, H later, U put back, Enter sends or opens. Not while typing. */
  const keys = useRef<(e: KeyboardEvent) => void>(() => {});
  keys.current = (e: KeyboardEvent) => {
    if (!container.current || container.current.closest("[hidden]") || e.defaultPrevented || e.metaKey || e.ctrlKey || e.altKey) return;
    if (reviewRoot !== null) {
      // A control can disappear as the sheet changes steps, leaving focus on the body.
      if (e.key === "Escape") {
        e.preventDefault();
        setReviewRoot(null);
      }
      return;
    }
    const target = e.target as HTMLElement | null;
    if (target && (target.matches?.("input:not([type=radio]), textarea, select") || target.isContentEditable || target.closest?.(".inbox-shelf"))) return;
    const key = e.key.toLowerCase();
    const rowAction = ["1", "2", "3", "e", "h", "enter"].includes(key);
    if (rowAction && target instanceof HTMLElement && target !== document.body && !container.current.contains(target)) return;
    // Enter on a focused control is that control's own (Later opens its menu); only elsewhere is it the open row's action.
    if (e.key === "Enter" && target?.closest?.("button, a, summary, input, [role=menuitem], [role=tab]")) return;
    const at = order.findIndex((r) => rowPlace(r) === openKey);
    const row = at >= 0 ? order[at] : undefined;
    const focusedRow = target?.closest?.<HTMLElement>('[data-testid="inbox-row"], [data-testid="chat-row"]');
    if (rowAction && focusedRow && (!row || focusedRow.dataset.key !== row.key)) return;
    if (rowAction && !focusedRow && target?.closest?.('button, a, summary, [role="button"], [role="tab"], [role="menuitem"]')) return;
    const openRowElement = () => [...(container.current?.querySelectorAll<HTMLElement>("[data-open][data-key]") ?? [])]
      .find((node) => node.dataset.key === row?.key);
    if (["1", "2", "3"].includes(key) && row) {
      if (e.repeat) return;
      const answer = openRowElement()?.querySelector<HTMLButtonElement>(`[data-answer-key="${key}"]:enabled`);
      if (!answer) return;
      answer.click();
    } else if (key === "j" || key === "k") {
      const next = order[at < 0 ? 0 : Math.min(Math.max(at + (key === "j" ? 1 : -1), 0), order.length - 1)];
      if (next && rowPlace(next) !== openKey) {
        keyboardFocus.current = next.key;
        toggle(next);
      }
    } else if (key === "e" && row && canDone(row)) {
      done(row);
    } else if (key === "h" && row && !rowSending(row, actions)) {
      if (!openRowElement()?.querySelector("[data-testid=row-later]:enabled")) return;
      setMenu(rowPlace(row));
    } else if (key === "u") {
      const last = [...lines].reverse().find((l) => l.entry.back) ?? triageState().done.find((d) => d.back);
      if (last) back(last.key);
    } else if (e.key === "Enter" && row) {
      const el = openRowElement();
      const box = el?.querySelector("textarea");
      if (box) box.focus();
      else {
        // A row with nothing of its own to do opens its session.
        (el?.querySelector<HTMLElement>("[data-primary], [data-primary-wrap] button")
          ?? (el?.querySelector(".iq-acts:not(.iq-triage) button, .iq-answers button") ? null
            : el?.querySelector<HTMLElement>("[data-testid=open-session]")))?.click();
      }
    } else {
      return;
    }
    e.preventDefault();
  };
  useEffect(() => {
    const on = (e: KeyboardEvent) => keys.current(e);
    window.addEventListener("keydown", on);
    return () => window.removeEventListener("keydown", on);
  }, []);

  /* New to the person: a team row the Library says is unread; any other row this page hasn't shown before. */
  const isNew = (row: Row) => (teamKeys(row).length > 0 && row.kind !== "permission" ? unread(row) :row.items.some((i) => fresh.has(seenKey(i))));
  const chatRow = (row: Row) => (
    <ChatRows key={row.key} row={row} client={client} stacked={stacked} open={openKey === rowPlace(row)}
      sessionTitle={ctx.sessionTitle(row.items[0])} openSession={ctx.goTo(row.items[0])}
      onToggle={() => toggle(row)} navigate={(route) => ctx.onNavigate?.(route)} onRead={() => void markRead(row)} />
  );

  /* Rows and the grey lines of rows acted on, each line where its row stood. */
  const withLines = (rows: Row[], part: Section, includeLines = true) => {
    const out: ({ row: Row } | { line: Line })[] = rows.map((row) => ({ row }));
    for (const l of includeLines ? [...drawnLines].reverse().filter((x) => x.part === part) : []) {
      const at = l.after ? out.findIndex((x) => ("row" in x ? rowPlace(x.row) : x.line.place) === l.after) : -1;
      if (at < 0) out.push({ line: l });
      else out.splice(at, 0, { line: l });
    }
    return out.map((x) => ("row" in x
      ? x.row.kind === "chat_work_request" && x.row.items[0].chat?.request
        ? <WorkRequestRow key={x.row.key} row={x.row} client={client} stacked={stacked} open={openKey === x.row.key} onToggle={() => toggle(x.row)}
          offerListed={x.row.items[0].chat.org === org && offerIds?.has(x.row.items[0].chat.request)}
          navigate={(route) => ctx.onNavigate?.(route)} onRead={() => void markRead(x.row)}
          hold={(state) => {
            if (state === "acting") {
              if (account) setHeldWork({ client, account, row: x.row, rejoins: chat.rejoins, completed: false });
            } else {
              if (state === "completed") setTeamExpanded(true);
              setHeldWork((current) => {
                if (current?.row.key !== x.row.key) return current;
                return state === "completed" ? { ...current, completed: true } : null;
              });
            }
          }} />
        : x.row.items[0].chat
        ? chatRow(x.row)
        : <QueueRow key={rowPlace(x.row)}
          row={x.row} stacked={stacked} open={openKey === rowPlace(x.row) || beforeVisit.current === rowPlace(x.row)} menu={menu === rowPlace(x.row) && !rowSending(x.row, actions)} isNew={isNew(x.row)}
          ctx={ctx} actions={actions} client={client} refresh={refresh} onToggle={() => toggle(x.row)} onDone={canDone(x.row) ? () => done(x.row) : undefined} doing={doing.has(x.row.key)}
          onLater={() => setMenu((m) => (m === rowPlace(x.row) ? null : rowPlace(x.row)))} onLaterAt={(at, sig) => later(x.row, at, sig)}
          settle={(entry, meta, replied) => settle(x.row, entry, meta, replied)}
          markRead={(item) => {
            if (!item) return void markRead(x.row);
            const current = store.getState().inbox.find((i) => itemKey(i) === itemKey(item));
            // A newer comment on the thread, even in the same words, is still unread.
            if (current && itemDecision(current) === itemDecision(item) && current.created_at === item.created_at) void markRead({ ...x.row, items: [item] });
          }} onReviewRoot={setReviewRoot} />
      : <DoneLine key={`line:${x.line.key}`} line={x.line} onBack={() => back(x.line.key)} />));
  };

  const waitCount = waitingRows.length + ownRows.length;
  const newTeam = otherNews.filter(isNew);
  const unreadTeam = newsRows.filter(unread);

  const teamLines = drawnLines.some((l) => l.part === "team");
  const hasTeamFold = otherNews.length > 0 || teamLines;
  const markAllRead = unreadTeam.length > 0 && waitCount === 0
    ? <button type="button" className="aside" data-testid="mark-all-read" onClick={() => void markRowsRead(unreadTeam)}>Mark all read</button>
    : null;
  const deferred = laterRows(queueItems, prefs).filter(({ row }) => byKind(row));
  const doneToday = triageState().done.filter((d) => !drawnLines.some((l) => l.key === d.key && l.entry.what === d.what));
  const clear = synced && waitCount === 0 && docs.length === 0 && teamRows.length === 0 && ownRows.length === 0 && drawnLines.length === 0;

  if (!synced) {
    return (
      <div className="iq" aria-busy="true" data-testid="inbox-loading">
        {(["Needs you", "From the team"] as const).map((name, s) => (
          <section key={name} aria-label={name}>
            <h2 className={`iq-sec-h${s === 0 ? " text-ink!" : ""}`}>{name}</h2>
            {[[62, 38], [34, 46]].map(([a, b], i) => (
              <div key={i} className="iq-item"><div className="iq-r"><span className="iq-u" /><span className="iq-sk av" />
                <div className="iq-sk-tx"><span className="iq-sk" style={{ width: `${a - s * 8 + i * 6}%` }} /><span className="iq-sk" style={{ width: `${b + s * 6}%` }} /></div>
                <div className="iq-end"><span className="iq-sk" style={{ width: 78, height: 24 }} /></div></div></div>
            ))}
          </section>
        ))}
      </div>
    );
  }

  return (
    <>
      {tabs && (
        <div className="iq-tabs" role="tablist" aria-label="Kinds" data-testid="inbox-tabs">
          <button type="button" role="tab" aria-selected={activeTab === "all"} onClick={() => setTab("all")}>All <i>{total}</i></button>
          {TABS.map((t) => {
            const n = pageItems.filter((i) => t.kinds.includes(i.kind)).length;
            return n > 0 && <button key={t.key} type="button" role="tab" aria-selected={activeTab === t.key} onClick={() => setTab(t.key)}>{t.label} <i>{n}</i></button>;
          })}
        </div>
      )}
      <div className="iq" ref={container} data-testid="inbox-queue">
        {Object.entries(actions.draftNotices).map(([key, { text, draft }]) => (
          <div key={key} className="iq-note" role="status">
            {text}
            {draft && <div className="whitespace-pre-wrap break-words">{draft}</div>}
            <button type="button" className="btn btn-quiet text-xs" onClick={() => actions.dismissDraftNotice(key)}>Dismiss</button>
          </div>
        ))}
        {anyChat && hint && (
          <p className="iq-calm" role="note" data-testid="chat-hint">
            Work requests, comments and replies in threads you follow arrive here. Mentions and direct messages are in Chat.
            <button type="button" aria-label="Hide this note" className="ml-auto grid size-6 place-items-center rounded-md text-ink-3 hover:text-ink" onClick={() => { dismissChatHint(); setHint(false); }}><CloseIcon size={14} /></button>
          </p>
        )}
        {clear ? (
          <>
            <div className="iq-clear" data-testid="all-clear">
              <b>Nothing needs you</b>
              {ctx.working.sessions > 0 && <span>{ctx.working.sessions} session{ctx.working.sessions === 1 ? " is" : "s are"} still working.</span>}
            </div>
            <OrgSwitchPrompt client={client} surface="inbox" className="mt-s2 pr-[10px]" refresh={refresh}
              onOpenAccount={ctx.onNavigate && (() => ctx.onNavigate?.({ screen: "account" }))} />
          </>
        ) : (
          <>
            <section aria-label="Needs you" data-testid="inbox-waiting">
              <h2 className="iq-sec-h">Needs you <span className="n" data-testid="waiting-count">{waitCount}</span></h2>
              {waitCount === 0 && !drawnLines.some((l) => l.part === "wait") && (
                <div className="iq-calm" data-testid="inbox-calm"><CheckIcon />Nothing needs you right now.{ctx.working.agents > 0 && <span>{ctx.working.agents} agent{ctx.working.agents === 1 ? " is" : "s are"} working.</span>}</div>
              )}
              {withLines(waitingRows, "wait")}
              {withLines(visibleOwn, "own")}
              {visibleOwn.length < ownRows.length && <button type="button" className="iq-link" onClick={() => setAllReady(true)}>
                <span>{ownRows.length - visibleOwn.length} more, ready when you are</span>
              </button>}
            </section>
          </>
        )}
        {docs.length > 0 && <section aria-label="Docs to review">
          <h2 className="iq-sec-h">Docs to review <span className="text-ink-3">{docs.length}</span><span className="aside">newest first</span></h2>
          <div className="iq-docs">
            {(allDocs ? docs : docs.slice(0, 8)).map((row) => {
              const item = row.items[0];
              const open = ctx.goTo(item);
              const note = actions.notes[itemKey(item)];
              return <div key={row.key} className="iq-doc" data-testid="inbox-row" data-kind={row.kind}>
                <button type="button" className="iq-doc-open" disabled={!open} onClick={open}>
                  {item.visual_id && item.visual_rev != null
                    ? <InboxPreview client={client} id={item.visual_id} rev={item.visual_rev} />
                    : <span className="iq-doc-art" aria-hidden="true"><FileIcon /></span>}
                  <span className="iq-t">{item.detail || kindLabel(item)}</span>
                  <span className="iq-m"><span>Design{ctx.sessionTitle(item) && ` · ${ctx.sessionTitle(item)}`}</span> <span>{ageOf(Date.now() - seenAt(item))}</span></span>
                </button>
                <div className="iq-doc-actions">
                  <button type="button" className="btn btn-quiet text-xs" disabled={actions.busy.has(itemKey(item))} onClick={() => done(row)}>Done</button>
                  <button type="button" className="btn btn-quiet text-xs" disabled={actions.busy.has(itemKey(item))}
                    onClick={() => setMenu((current) => current === rowPlace(row) ? null : rowPlace(row))}>Later</button>
                  {menu === rowPlace(row) && <LaterMenu row={row} onPick={(at, sig) => later(row, at, sig)} />}
                </div>
                {note && <p role={note.failed ? "alert" : "status"}>{note.text}</p>}
              </div>;
            })}
          </div>
          {docs.length > 8 && <button type="button" className="iq-link" onClick={() => setAllDocs((shown) => !shown)}>
            <span>{allDocs ? "Show fewer" : `Show all ${docs.length}`}</span>
          </button>}
        </section>}
        {hasTeamFold && (
          <section aria-label="From the team" data-testid="inbox-team">
            <h2 className="iq-sec-h">
              <button type="button" className="iq-team-toggle" aria-expanded={teamExpanded}
                onClick={() => setTeamExpanded((previous) => !previous)}>
                <ChevronRightIcon />From the team <span className="text-ink-3">{otherNews.length}</span>
              </button>
              {newTeam.length > 0 && <span className="n" data-testid="team-count"><StateMark mark="waiting" label={`${newTeam.length} new`} /></span>}
              {markAllRead}</h2>
            <div hidden={!teamExpanded}>
              {withLines(otherNews, "team")}
            </div>
          </section>
        )}
        {account && (threadRows.length > 0 || !kinds) && (
          <QuietThreads key={JSON.stringify(account)} client={client} account={account} stacked={stacked} replyCount={threadRows.length}
            unreadReplies={threadRows.some(unread)} expanded={threadsExpanded} onExpanded={setThreadsExpanded}
            showQuiet={!kinds} actions={!hasTeamFold ? markAllRead : null}
            shown={threadRows.flatMap((r) => r.items.map((i) => `${i.chat?.conv}:${i.chat?.root}`)).join(" ")}
            open={(conv, root) => ctx.onNavigate?.({ screen: "chat", conv, thread: root })}>
            {threadRows.length > 0 && <div data-testid="inbox-threads">{threadRows.map(chatRow)}</div>}
          </QuietThreads>
        )}
        <LaterRows entries={deferred} onBack={back} />
        {(doneToday.length > 0 || fyi.length > 0) && (
          <details className="iq-fold" open={allDone} onToggle={(e) => setAllDone((e.target as HTMLDetailsElement).open)} data-testid="done-today">
            <summary><ChevronRightIcon /><b>Done today</b> {doneToday.length + fyi.length}<span className="aside">{summaryOf(doneToday)}</span></summary>
            {withLines(fyi, "wait", false)}
            {doneToday.map((d) => (
              <div key={`${d.key}:${d.what}:${d.at}`} className="iq-dl" data-testid="done-entry" data-key={d.key} data-what={d.what}>
                <CheckIcon /><span className="what"><b>{d.what}</b> {quoted(d) ? `“${d.text}”` : `· ${d.text}`}</span><span>{d.where}</span>
                <span className="at">{formatTime(new Date(d.at))}</span>
                {d.back ? <button type="button" className="back" data-testid="put-back" onClick={() => back(d.key)}>Put back</button> : <span />}
              </div>
            ))}
          </details>
        )}
      </div>
      {reviewRoot !== null && <InboxReviewSheet key={reviewRoot} root={reviewRoot} openUrl={ctx.openUrl} onClose={() => setReviewRoot(null)} />}
    </>
  );
}

function LaterRows({ entries, onBack }: { entries: ReturnType<typeof laterRows>; onBack(key: string): void }) {
  if (!entries.length) return null;
  return <details className="iq-fold" data-testid="inbox-later">
    <summary><ChevronRightIcon /><b>Later</b> {entries.length}</summary>
    {entries.map(({ row, key, until }) => {
      const date = until === undefined ? null : new Date(until);
      return <div className="iq-later-row" key={key} data-key={key}>
        <div>
          <div>{titleOf(row)}</div>
          <small>{date ? `Back ${formatTime(date, { month: "short", day: "numeric", hour: "numeric", minute: "2-digit" })}` : "When the last approval arrives"}</small>
        </div>
        <button type="button" className="btn btn-quiet text-xs" onClick={() => onBack(key)}>Bring back</button>
      </div>;
    })}
  </details>;
}

/* An offer is answered with Allow or Keep asking, either of which dismisses it: no Done of its own. */
const canDone = (row: Row) => row.kind !== "org_notice" && row.kind !== "media_batch" && row.kind !== "media_offer"
  && row.items.every(dismissible) && !row.items.some((item) => item.preflight?.kind === "consent");

const quoted = (d: DoneEntry) => d.what === "Answered" || d.what === "Replied";

const NOUN: Record<string, string> = { Answered: "answered", Replied: "replied", "Opened PR": "PR opened", "Set aside": "set aside", Read: "read", Done: "done" };
function summaryOf(done: DoneEntry[]): string {
  const counts = new Map<string, number>();
  for (const d of done) counts.set(d.what, (counts.get(d.what) ?? 0) + 1);
  return [...counts].map(([what, n]) => `${n} ${NOUN[what] ?? what.toLowerCase()}`).join(" · ");
}

function DoneLine({ line, onBack }: { line: Line; onBack(): void }) {
  const { entry } = line;
  return (
    <div className="iq-item doneline" role="status" data-testid="inbox-line" data-key={line.key} data-what={entry.what}>
      <div className="iq-r">
        <span className="iq-u" /><span className="iq-av tick"><StateMark mark="done" label="Done" /></span>
        <div className="iq-tx"><div className="iq-t truncate">{entry.what} {quoted(entry) ? `“${entry.text}”` : `· ${entry.text}`}{line.meta && <span className="text-ink-3"> · {line.meta}</span>}</div></div>
        <div className="iq-end">
          {entry.back
            ? <button type="button" className="btn btn-quiet text-xs" data-testid="put-back" onClick={onBack}>Put back <kbd className="iq-kbd">U</kbd></button>
            : <span className="iq-age">just now</span>}
        </div>
      </div>
    </div>
  );
}

interface RowProps {
  row: Row;
  open: boolean;
  menu: boolean;
  isNew: boolean;
  ctx: QueueContext;
  actions: InboxActions;
  client: DaemonClient;
  refresh(): Promise<void>;
  onToggle(): void;
  onReviewRoot(root: string): void;
  onDone?(): void;
  /* Its Done is out, waiting for the Library: Done waits too. */
  doing?: boolean;
  onLater(): void;
  onLaterAt(until: number, sig?: string): void;
  settle(entry: Omit<DoneEntry, "key" | "at">, meta?: string | null, replied?: InboxItemDTO): void;
  markRead(item?: InboxItemDTO): void;
}

const stop = (f: () => void) => (e: { stopPropagation(): void }) => {
  e.stopPropagation();
  f();
};

function linkedSessions(items: InboxItemDTO[], ctx: QueueContext) {
  const sessions = new Map<string, InboxItemDTO>();
  for (const item of items) {
    const root = ctx.sessionRoot(item);
    if (root && !sessions.has(root)) sessions.set(root, item);
  }
  return [...sessions.values()];
}

function QueueRow(props: RowProps & { stacked: boolean }) {
  const { row, stacked, open, menu, isNew, ctx, actions, onToggle } = props;
  const title = titleOf(row, ctx);
  const push = pushOf(row, ctx);
  const age = Date.now() - Math.min(...row.items.map((i) => seenAt(i)));
  const note = row.items.map((i) => actions.notes[itemKey(i)]).find(Boolean);
  const agent = row.items[0];
  const root = ctx.sessionRoot(agent);
  const isRoot = !agent.worker_name && !!agent.agent_id && agent.agent_id === root;
  const read = row.part === "team" && !unread(row) && row.items.some((i) => i.read === true);
  return (
    <div className={`iq-item${isNew ? " new" : ""}${read ? " read" : ""}${open ? " open" : ""}${menu ? " hov" : ""}`} data-testid="inbox-row" data-kind={row.kind} data-key={row.key}
      data-part={row.part} data-layout={stacked ? "stacked" : "inline"} data-open={open || undefined} data-new={isNew || undefined} data-read={read || undefined} aria-label={title}>
      <div className="iq-r" data-testid="row-summary" data-waiting-plan={agent.visual_kind === "plan" ? agent.visual_id : undefined}
        onClick={onToggle}>
        <span className="iq-u">
          {row.items.some(isStopped) && <StateMark mark="needs" shape="dot" label="Needs you" />}
        </span>
        <Avatar row={row} isRoot={isRoot} />
        <div className="iq-tx" data-row-trigger role="button" tabIndex={0} aria-expanded={open}
        onKeyDown={(event) => {
          if (event.key !== "Enter" && event.key !== " ") return;
          if (event.key === "Enter" && open) return;
          event.preventDefault();
          onToggle();
        }}>
          {row.part === "team" && unread(row) && <span className="sr-only">Unread </span>}
          <div className="iq-t" data-field="title" title={title}>{push ? <><span className="iq-who">{push}</span><span className="iq-push">{PUSH_WORDS}</span></> : title}</div>
          <div className="iq-m">{joined(metaOf(row, ctx, open))}</div>
        </div>
        <div className="iq-end">
          {open && <div className="iq-acts iq-triage" onClick={(event) => event.stopPropagation()}
            onKeyDown={(event) => { if (event.key === " " || event.key === "Enter") event.stopPropagation(); }}>
            {props.onDone && <button type="button" className="btn btn-quiet text-xs" data-testid="row-done"
              data-action={row.kind === "plan_ship_ready" ? "not-yet" : undefined}
              disabled={props.doing || row.items.some((i) => actions.busy.has(itemKey(i)))} onClick={props.onDone}>{row.kind === "plan_ship_ready" ? "Not yet" : "Done"} <Kbd k="E" /></button>}
            <LaterControl {...props} />
          </div>}
          <span className="iq-age">{ageOf(age)}</span>
        </div>
      </div>
      {open && <RowBody {...props} title={title} />}
      {note && <p className={`iq-note ${note.failed ? "text-fail" : "text-pass"}`} role={note.failed ? "alert" : "status"}>{note.text}</p>}
    </div>
  );
}

function GrantAccess({ item, client, actions, refresh }: { item: InboxItemDTO; client: DaemonClient; actions: InboxActions; refresh(): Promise<void> }) {
  const pending = useRef(false);
  const [busy, setBusy] = useState(false);
  const [done, setDone] = useState<"grant" | "decline" | null>(null);
  const resolve = async (action: "grant" | "decline") => {
    if (pending.current || !item.from_person || !item.access_role || item.doc == null) return;
    pending.current = true;
    setBusy(true);
    try {
      await client.writeSharedDesign(String(item.doc), `access-requests/${encodeURIComponent(item.from_person.sub)}/${action}`, { role: item.access_role });
      setDone(action);
      actions.settle(item);
      await refresh();
    } catch (e) {
      actions.report(item, e instanceof Error ? e.message : String(e));
    } finally {
      pending.current = false;
      setBusy(false);
    }
  };
  const disabled = busy || done !== null || !item.access_role || !item.from_person || item.doc == null;
  return <span className="inline-flex gap-2">
    <button type="button" className="btn btn-primary text-xs" disabled={disabled} onClick={stop(() => void resolve("grant"))}>
      {done === "grant" ? "Access granted" : `Grant ${item.access_role} access`}
    </button>
    <button type="button" className="btn btn-quiet text-xs" disabled={disabled} onClick={stop(() => void resolve("decline"))}>
      {done === "decline" ? "Declined" : "Decline"}
    </button>
  </span>;
}

function LaterMenu({ row, onPick }: { row: Row; onPick(until: number, sig?: string): void }) {
  const menu = useRef<HTMLDivElement>(null);
  useLayoutEffect(() => {
    menu.current?.querySelector("button")?.focus();
  }, []);
  return (
    <div ref={menu} className="iq-menu" role="menu" aria-label="Later" data-testid="later-menu">
      {laterTimes().map((t) => <button key={t.label} type="button" role="menuitem" onClick={stop(() => onPick(t.at))}>{t.label} <span>{t.time}</span></button>)}
      {row.kind === "signoff_progress" && <button type="button" role="menuitem" onClick={stop(() => onPick(Number.MAX_SAFE_INTEGER, signoffSig(row)))}>When the last approval arrives <span>auto</span></button>}
    </div>
  );
}

function LaterControl({ row, menu, actions, onLater, onLaterAt }: Pick<RowProps, "row" | "menu" | "actions" | "onLater" | "onLaterAt">) {
  return <>
    <button type="button" className="btn btn-quiet text-xs" data-testid="row-later" aria-haspopup="menu"
      aria-expanded={menu} disabled={rowSending(row, actions)} onClick={onLater}>Later <Kbd k="H" /></button>
    {menu && <div className="basis-full"><LaterMenu row={row} onPick={onLaterAt} /></div>}
  </>;
}

/* Actions for open rows whose kind has no dedicated body controls. */
function goOf({ row, ctx, actions, settle, markRead, refresh, client }: RowProps): ReactNode {
  const item = row.items[0];
  const btn = (label: string, onClick: (() => void) | undefined) => (
    <button type="button" className="btn btn-primary text-xs" data-testid="row-go" data-primary
      disabled={!onClick || row.items.some((i) => actions.busy.has(itemKey(i)))} onClick={stop(() => onClick?.())}>{label}</button>
  );
  const nav = ctx.onNavigate;
  switch (row.kind) {
    case "shared_with_you":
      return btn("Open plan", item.doc == null || !nav ? undefined : () => {
        markRead();
        nav(sharedDesignRoute(item, ctx));
      });
    case "access_requested":
      return <GrantAccess item={item} client={client} actions={actions} refresh={refresh} />;
    case "changes_requested":
    case "signed_off":
      return item.doc != null && nav ? null : btn("Open plan", undefined);
    case "doc":
      return item.doc != null && nav ? null : btn("Open document", undefined);
    case "provider_update":
      return item.action ? btn("Update", () => actions.run(item, "provider-update", {},
        (ok) => ok && settle({ what: "Update queued", text: titleOf(row), where: "", back: false }))) : null;
    case "github_review": {
      // Looking at it answers nothing: the row stays until GitHub says so, or Done.
      const url = item.url;
      return url && ctx.openUrl ? btn("Open on GitHub", () => { void ctx.openUrl!(url); }) : null;
    }
    case "pr_opened":
    case "pr_failed": {
      const url = item.url;
      if (url && ctx.openUrl) return btn("Open on GitHub", () => { void ctx.openUrl!(url); actions.run(item, "pr-not-now", {}); });
      if (item.kind !== "pr_failed") return null;
      const review = ctx.review(item);
      if (review) return btn("Review & open PR", review);
      return null;
    }
    case "plan":
    case "plan_paused":
    case "plan_approved":
    case "plan_compare":
    case "plan_compared":
    case "visual":
      // Every plan card opens its reader, where Build is: no card builds on its own.
      if (!opensVisual(item)) return null;
      if (isPlan(item) || PLAN_CARD_KINDS.includes(item.kind)) return ctx.goTo(item) ? null : btn("Open plan", undefined);
      return btn("Open visual", ctx.goTo(item));
    default:
      // Its way to the session is the row's text link (ItemLinks).
      return null;
  }
}

const Kbd = ({ k }: { k: string }) => <kbd>{k}</kbd>;

/* The open row: the answer box, the thread, or a preview, with the screen's one green action. */
function RowBody(props: RowProps & { title: string }) {
  const { row, ctx, markRead } = props;
  const item = row.items[0];
  const nav = ctx.onNavigate;
  const planLink = OWNERSHIP_KINDS.includes(row.kind) && nav
    ? () => {
      if (row.part === "wait") markRead();
      nav(sharedDesignRoute(item, ctx));
    } : undefined;
  const primaryLink = OWNERSHIP_KINDS.includes(row.kind) || ["doc", "signed_off", "changes_requested"].includes(row.kind)
    || (opensVisual(item) && (isPlan(item) || PLAN_CARD_KINDS.includes(row.kind)));
  const sessions = linkedSessions(row.items, ctx);
  return (
    <div className="iq-body" data-testid="row-body">
      {row.kind === "permission" ? ctx.permission(row) : <>
      {row.kind === "question" && itemDetail(item, titleOf(row))}
      <ItemLinks item={item} ctx={ctx} named={sessions.length > 1} primary={primaryLink} showDocument={row.kind !== "org_notice" && row.kind !== "review_requested" && !(row.kind === "shared_with_you" && row.items.length > 1)} onOpenDocument={planLink} />
      {sessions.filter((i) => ctx.sessionRoot(i) !== ctx.sessionRoot(item))
        .map((i) => <ItemLinks key={ctx.sessionRoot(i)} item={i} ctx={ctx} named showDocument={false} />)}
      {row.kind === "question" && <RelatedInfo results={row.items[0].related ?? undefined} onNavigate={ctx.onNavigate} />}
      <RowContents {...props} />
      </>}
    </div>
  );
}

function RowContents(props: RowProps & { title: string }) {
  const { row, ctx, actions, refresh, settle, markRead, title } = props;
  const item = row.items[0];
  const triage = null;
  const go = ctx.goTo(item);
  const nav = ctx.onNavigate;

  // A draft belongs to this question's request ID.
  if (row.kind === "question") return <AnswerBox key={item.request_id ?? "question"} {...props} triage={triage} />;
  if (row.kind === "shared_doc_comment") return <Threads {...props} triage={triage} />;
  if (row.kind === "plan_ship_ready") return <ShipReady {...props} />;
  if (row.kind === "media_batch") return <>
    <MediaBatch item={item} client={props.client} refresh={refresh} />
    <div className="iq-acts">{triage}</div>
  </>;
  if (row.kind === "media_offer" && item.media_offer) return <>
    <MediaOffer key={item.media_offer.id} offer={item.media_offer} client={props.client} refresh={refresh}
      onOpenRules={nav && (() => nav({ screen: "settings", tab: "automation" }))} />
    <div className="iq-acts">{triage}</div>
  </>;
  if (row.kind === "media_hosting_interest") return <>
    {itemDetail(item)}
    <div className="iq-acts">{triage}</div>
  </>;
  if (row.kind === "media_post_blocked") return <>
    {itemDetail(item)}
    <div className="iq-acts">
      {nav && <button type="button" className="btn btn-quiet" onClick={() => nav({ screen: "media", view: "sent", item: item.request_id ?? undefined })}>See what went out</button>}
      {triage}
    </div>
  </>;
  if (row.kind === "media_digest") return <>
    {itemDetail(item)}
    <div className="iq-acts">{triage}</div>
  </>;

  if (row.kind === "review_requested" || (row.kind === "shared_with_you" && row.items.length > 1)) {
    // The plan itself is read and answered on its own page.
    // A comment share waits under Needs you until it is read: opening one plan reads only that plan.
    const open = (i: InboxItemDTO) => { markRead(row.kind === "shared_with_you" ? i : undefined); nav?.(sharedDesignRoute(i, ctx)); };
    const link = (i: InboxItemDTO, label: ReactNode) => <button type="button" className="btn btn-primary text-xs" data-primary={i === item || undefined}
      disabled={i.doc == null || !nav} onClick={() => open(i)}>{label}</button>;
    return <>
      {row.items.length > 1 && <div className="iq-people">{row.items.map((i) => <div key={itemKey(i)}>
        {i.detail || "Plan"} {decisionCount(i)}
        {link(i, "Open plan")}
      </div>)}</div>}
      <div className="iq-acts">
        {row.items.length === 1 && <>{link(item, <>Open plan <Kbd k="⏎" /></>)}{decisionCount(item)}</>}
        {triage}
      </div>
    </>;
  }

  if (row.kind === "signoff_progress") {
    const s = item.signoff;
    return (
      <>
        <div className="iq-people" data-testid="signoff-people">
          {item.from_person && <div><i>✓</i>{personName(item.from_person)} <span>approved</span></div>}
          {s && s.signed > 1 && <div><i>✓</i>{s.signed - 1} more <span>approved</span></div>}
          {(s?.waiting ?? []).map((p) => <div key={p.sub} className="todo"><i>○</i>{personName(p)} <span>asked</span></div>)}
        </div>
        {s && <p>The build waits for all required approvals.</p>}
        <div className="iq-acts">
          <button type="button" className="btn btn-primary text-xs" data-primary disabled={item.doc == null || !nav}
            onClick={() => nav?.(sharedDesignRoute(item, ctx))}>Open plan <Kbd k="⏎" /></button>
          {triage}
        </div>
      </>
    );
  }

  if (OWNERSHIP_KINDS.includes(row.kind)) {
    return (
      <>
        <div className="iq-facts">{joined(ownershipMeta(item))}</div>
        <div className="iq-acts">
          {(item.doc == null || !nav) && <button type="button" className="btn btn-primary text-xs" disabled>Open plan</button>}
          {triage}
        </div>
      </>
    );
  }

  if (row.kind === "org_notice") {
    return (
      <>
        {row.items.length > 1
          ? <div className="iq-people">{row.items.map((i) => <div key={itemKey(i)}><i>○</i>{i.reason} <button type="button" className="btn btn-quiet text-xs" onClick={() => actions.run(i, "read", {})}>Mark read</button></div>)}</div>
          : item.detail && <p>from your org's {item.detail}</p>}
        <div className="iq-acts">
          {row.items.length === 1 && <button type="button" className="btn btn-primary text-xs" data-primary data-testid="row-go" disabled={actions.busy.has(itemKey(item))}
            onClick={() => actions.run(item, "read", {}, (ok) => ok && settle({ what: "Read", text: title, where: "", back: false }))}>Mark read <Kbd k="⏎" /></button>}
          {triage}
        </div>
      </>
    );
  }

  if (row.kind === "pr_ready") {
    const branch = ctx.branch(item);
    const review = ctx.review(item);
    return (
      <>
        <div className="iq-facts">{branch && <span>{branch}</span>}{ctx.repoName(item) && <span>{ctx.repoName(item)}</span>}{joined(prFacts(item))}</div>
        <div className="iq-acts">
          <span data-primary-wrap><OpenPr item={item} actions={actions} onDone={() => void refresh()} openUrl={ctx.openUrl}
            onOpened={() => recordDone({ key: row.key, what: "Opened PR", text: title, where: ctx.repoName(item) ?? "", back: false, at: Date.now() })} /></span>
          {review && <button type="button" className="btn btn-secondary text-xs" onClick={review}>Review changes first</button>}
          {triage}
        </div>
      </>
    );
  }

  // Every other kind: its detail and its own controls, the way to its session, and triage.
  const detail = itemDetail(item, title);
  const root = item.root_id ?? item.agent_id;
  const review = ctx.review(item) ?? (item.kind === "pr_failed" && !item.url && root ? () => props.onReviewRoot(root) : undefined);
  const controls = itemControls({ item, actions, repo: ctx.repo(item), onDone: () => void refresh(), onGo: go, onReview: review, onNavigate: nav, openUrl: ctx.openUrl });
  const primary = controls === null && goOf(props);
  return (
    <>
      {detail && <div className="text-[13px] leading-[1.55] text-ink-2">{detail}</div>}
      {(controls || primary) && <div className="iq-acts">
        {controls}
        {primary && <span data-primary-wrap>{primary}</span>}
        {triage}
      </div>}
    </>
  );
}

/* "Ready to ship?": what was done against the plan, Mark shipped (the plan is marked, the row settles) and
   Not yet (the Inbox's dismiss, which brings it back once more of the plan merges). */
function ShipReady(props: RowProps & { title: string }) {
  const { row, client, actions, refresh, doing, settle, title } = props;
  const item = row.items[0];
  const ship = () => {
    const plan = item.plan_id;
    if (!plan) return;
    actions.send(item, () => client.shipPlan(plan, "shipped", item.plan_version), () => {
      settle({ what: "Marked shipped", text: title, where: "", back: false });
      libraryChanged();    // the plan's card moves too
      void refresh();
    });
  };
  const busy = !!doing || actions.busy.has(itemKey(item));
  const notDone = item.not_done ?? [];
  return (
    <>
      <div className="iq-facts">{mergedOf(item)}</div>
      {notDone.length > 0 && (
        <div className="iq-people" data-testid="not-done">
          {notDone.map((card, i) => <div key={i} className="todo"><i>○</i>{card} <span>not done</span></div>)}
        </div>
      )}
      <div className="iq-acts">
        <button type="button" className="btn btn-primary text-xs" data-primary data-action="ship" disabled={busy || !item.plan_id} onClick={ship}>Mark shipped <Kbd k="⏎" /></button>
      </div>
    </>
  );
}

/* The answer box: Enter sends it to the agent at once (Shift+Enter is a new line). Taken, the row settles to
   "Answered" and says the agent is working again; refused (the session closed meanwhile), the row stays open
   with the text and one line saying why. */
function AnswerBox({ row, ctx, actions, settle, triage }: RowProps & { triage: ReactNode }) {
  const item = row.items[0];
  const menu = menuQuestion(item);
  const who = ctx.who(item) ?? "agent";
  const isRoot = !item.worker_name && !!item.agent_id && item.agent_id === ctx.sessionRoot(item);
  return <QuestionMenu key={`${itemKey(item)}:${itemDecision(item)}`} item={item} actions={actions} triage={triage}
    draftKey={{ item: itemKey(item), revision: itemDecision(item), owner: actions.draftOwner }}
    placeholder={`Answer ${isRoot ? "brindle" : `the ${who}`}…`}
    onAnswered={(text) => {
      const where = menu ? null : ctx.sessionTitle(item);
      settle({ what: "Answered", text, where: where ?? "", back: false }, [`${who} is working again`, where].filter(Boolean).join(" · "));
    }} />;
}

/* A design's comment threads, read from the Library when the row opens (the inbox row carries only the newest
   words), each with its reply box. A reply posts to that thread; the row then settles as replied, and is read. */
function Threads({ row, ctx, client, actions, settle, markRead, triage }: RowProps & { triage: ReactNode }) {
  const item = row.items[0];
  const doc = String(item.doc ?? "");
  const repo = ctx.repo(item) ?? undefined;
  const [design, setDesign] = useState<SharedDesignDTO | null>(null);
  const [failed, setFailed] = useState<string | null>(null);
  const ids = row.items.map((i) => i.thread_id);
  useEffect(() => {
    // The answer belongs to the doc this row was opened on; a later row's read must not be overwritten by it.
    let live = true;
    client.sharedDesign(doc, repo).then((d) => live && setDesign(d), (e: unknown) => live && setFailed(e instanceof Error ? e.message : String(e)));
    return () => {
      live = false;
    };
  }, [client, doc, repo]);
  const threads = (design?.threads ?? []).filter((t) => ids.includes(t.id));
  const nav = ctx.onNavigate;
  // The way to the doc and triage share the last thread's row of actions, beside its Reply.
  const rest = (
    <>
      {nav && <ItemActionLink label="Open in the plan" onOpen={() => nav(sharedDesignRoute(item, ctx))} />}
      {triage}
    </>
  );
  if (threads.length === 0) {
    return (
      <>
        <div className="iq-thread" data-testid="thread">
          {row.items.map((i) => <div key={itemKey(i)}>
            <Msg who={personName(i.from_person)} sub={i.from_person?.sub} at={null} text={i.excerpt ?? i.reason} />
            <RelatedInfo results={i.related ?? undefined} onNavigate={nav} />
          </div>)}
          {failed && <p className="text-fail" role="alert">{failed}</p>}
        </div>
        <div className="iq-acts">{rest}</div>
      </>
    );
  }
  return (
    <>
      {threads.map((t, i) => {
        const source = row.items.find((item) => item.thread_id === t.id)!;
        return <Thread key={t.id} thread={t} item={source} doc={doc} rev={design!.rev} repo={repo} client={client} actions={actions} after={i === threads.length - 1 ? rest : null}
          related={<RelatedInfo results={source.related ?? undefined} onNavigate={nav} />}
          onSent={(text) => {
            markRead(source);
            settle({ what: "Replied", text, where: titleOf(row), back: false }, null, source);
          }} />;
      })}
    </>
  );
}

function Msg({ who, sub, you, at, text, brindle = false }: { who: string; sub?: string; you?: boolean; at: number | null; text: string; brindle?: boolean }) {
  return (
    <div className="iq-msg" data-testid="thread-msg" data-author={brindle ? "brindle" : undefined}>
      {brindle ? <BrindleAvatar /> : <PersonAvatar name={who} sub={sub} you={you} appearance={{ className: "iq-av" }} />}
      <div><div className="who"><b>{brindle ? "brindle" : who}</b>{at !== null && ` · ${ageOf(Date.now() - at * 1000)}`}</div><p>{text}</p></div>
    </div>
  );
}

function Thread({ thread, item, doc, rev, repo, client, actions, after, related, onSent }: { thread: PlanThreadDTO; item: InboxItemDTO; doc: string; rev: number; repo?: string; client: DaemonClient; actions: InboxActions; after: ReactNode; related: ReactNode; onSent(text: string): void }) {
  const draft = useInboxDraft({ item: JSON.stringify(["comment", doc, thread.id]), revision: rev, owner: actions.draftOwner });
  const sending = actions.busy.has(itemKey(item));
  const send = (e?: FormEvent) => {
    e?.preventDefault();
    const said = draft.text.trim();
    if (!said || actions.sending.length > 0) return;
    actions.reply(item, () => client.writeSharedDesign(doc, "comments", { rev, parent: thread.id, text: said, ...(repo ? { repo } : {}) }),
      draft.text, (ok) => {
        if (!ok) return;
        draft.clear();
        onSent(said);
      });
  };
  return (
    <form onSubmit={send} data-testid="thread-form" data-thread={thread.id}>
      {thread.anchor.quote && <div className="iq-quote">On “{thread.anchor.quote}”</div>}
      <div className="iq-thread" data-testid="thread">
        <Msg who={thread.author_name ?? (thread.author === "person" ? "You" : "A teammate")} sub={teammateSub(thread.author)} you={thread.author === "person"} at={thread.at} text={thread.text} brindle={isBrindleAuthor(thread)} />
        {(thread.replies ?? []).map((r) => <Msg key={r.id} who={r.author_name ?? (r.author === "person" ? "You" : "A teammate")} sub={teammateSub(r.author)} you={r.author === "person"} at={r.at} text={r.text} brindle={isBrindleAuthor(r)} />)}
      </div>
      {related}
      <div className="iq-box"><textarea rows={2} placeholder="Reply in this thread…" aria-label="Your reply" data-testid="reply-box" readOnly={sending} {...draft.textarea}
        onKeyDown={(e) => { if (e.key === "Enter" && !e.shiftKey && !e.nativeEvent.isComposing) { e.preventDefault(); send(); } }} /></div>
      {sending && <span role="status">Sending…</span>}
      <div className="iq-acts"><button type="submit" className="btn btn-primary text-xs" data-testid="reply-send" disabled={actions.sending.length > 0}>Reply <Kbd k="⏎" /></button>{after}</div>
    </form>
  );
}
