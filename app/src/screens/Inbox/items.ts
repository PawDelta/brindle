/* What the app knows about each inbox item kind (service/inbox.py items):
   its heading, what it asks of the person, the id its actions are posted
   under, and which action answers it first. */

import { LOGIN_PROVIDERS, type InboxAction, type LoginProvider } from "../../api/client";
import type { InboxItemDTO } from "../../api/schema";
import { providerLabel } from "../../api/providers";
import { isNotice, offerOf, switchLine } from "../../components/ProviderSwitch/ProviderSwitch";

/* The provider a credentials item is about: the sign-in route the engine
   names on the item (`action`: POST /v1/providers/{p}/login, engine branch
   desktop/permission-items), else the CLI its detail names ("claude
   /login", "codex login"), else the agent's own (`provider`: its record's),
   else Claude Code. */
export function loginProvider(item: InboxItemDTO, provider?: string | null): LoginProvider {
  const known = (name: string | null | undefined): name is LoginProvider => (LOGIN_PROVIDERS as readonly string[]).includes(name ?? "");
  const routed = item.action?.path.match(/^(?:\/v1)?\/providers\/([^/]+)\/login$/)?.[1];
  if (known(routed)) return routed;
  const named = (item.detail ?? "").trim().split(/\s+/)[0];
  if (known(named)) return named;
  if (named === "agy") return "antigravity";
  return known(provider) ? provider : "claude";
}

/* Shared design docs (service/inbox._review_items): each card opens the doc. */
export const REVIEW_KINDS = ["review_requested", "changes_requested", "signed_off", "shared_with_you", "access_requested"];

/* A plan changed hands, or its owner updated it to match the code (inbox_team.OWNERSHIP): who did it (from_person),
   the owner now (to_person), the plan. Of one part of a plan (`part`): it can start, or it changed hands. */
export const OWNERSHIP_KINDS = ["plan_taken", "plan_released", "plan_assigned", "plan_moved", "plan_admin_released", "plan_as_built", "part_ready", "part_moved"];

/* Team rows told apart by their Library key, not an agent's id. */
const TEAM_ROW_KINDS = ["signoff_progress", "shared_doc_comment", "shared_with_you", "access_requested", ...OWNERSHIP_KINDS];

export const isWaitingApproval = (item: InboxItemDTO) => item.kind === "waiting_approval";
export type SentWorkItem = InboxItemDTO & { kind: "sent_work_request"; request_id: string };
export const isSentWork = (item: InboxItemDTO): item is SentWorkItem =>
  item.kind === "sent_work_request" && !!item.request_id;
export const isShelfOnly = (item: InboxItemDTO) =>
  isWaitingApproval(item) || item.kind === "sent_work_request" || item.kind === "team_waits_unavailable";

export const KIND_LABEL: Record<string, string> = {
  doc: "Doc to read",
  review_requested: "Needs your approval",
  plan_paused: "Building paused",
  plan_approved: "Plan approved",
  plan_ship_ready: "Ready to ship?",
  plan_compare: "Plan and code",
  plan_compared: "Plan checked",
  shared_with_you: "Shared with you",
  access_requested: "Access requested",
  changes_requested: "Changes requested",
  signed_off: "Ready to build",
  signoff_progress: "Approvals",
  plan_taken: "Plan taken",
  plan_released: "Plan released",
  plan_assigned: "Assigned to you",
  plan_moved: "Plan moved",
  plan_as_built: "Plan updated",
  plan_admin_released: "Released by an admin",
  part_ready: "Ready to start",
  part_moved: "Part moved",
  waiting: "Waiting for you",
  permission: "Permission",
  question: "Question",
  paused: "Session paused",
  review: "Branch to review",
  merge_failed: "Merge failed",
  pr_ready: "Pull request",
  pr_failed: "Pull request",
  pr_opened: "Pull request",
  github_review: "Review requested",
  proposed_checks: "Proposed checks",
  credentials: "Credentials",
  login: "Cloud login",
  org_notice: "Org notice",
  provider_update: "Provider update",
  org_blocked: "Org policy",
  setup: "Setup",
  idle_stopped: "Stopped while idle",
  plan_offer: "Plan first?",
  provider_switch: "Provider switch",
  provider_switch_back: "Provider switch",
  handover: "Provider ran out",
  // Team chat (card c2)
  chat_mention: "Mention",
  chat_direct: "Direct message",
  chat_thread_reply: "Thread reply",
  chat_question: "Question",
  chat_answer: "Answer",
  chat_told: "Request",
  chat_work_request: "Work request",
  chat_rule_suggestion: "Rule suggestion",
  chat_unsent: "Not sent",
};

/* What the app can repair itself for a `setup` item, by its `fix` (engine
   M10, service/inbox._setup_items): the button's name, what pressing it
   does on the engine, and one line on the card saying so. The route is
   the engine's (POST /v1/setup/codex-hook), a job the card follows. */
export const FIXES: Record<string, { label: string; help: string; route: "setupCodexHook" }> = {
  codex_hook_trust: {
    label: "Fix",
    help: "Fix makes Codex trust brindle's permission hook again, so Codex workers' permission requests reach the Inbox instead of stopping their terminals.",
    route: "setupCodexHook",
  },
};

/* A setup item with a fix the app has a button for. */
export const fixable = (item: InboxItemDTO): boolean => item.kind === "setup" && !!item.fix && item.fix in FIXES;

export const isPlan = (item: InboxItemDTO): boolean => item.kind === "plan" || (item.kind === "visual" && item.visual_kind === "plan");

export const kindLabel = (item: InboxItemDTO) => isPlan(item) ? "plan" : (KIND_LABEL[item.kind] ?? item.kind);

export function inboxLine(text: string, limit = 120): string {
  const line = text.trim().split(/[\r\n]/, 1)[0].trim();
  return line.length > limit ? `${line.slice(0, limit - 1).trimEnd()}…` : line;
}

function failedPrTitle(item: InboxItemDTO): string {
  if (item.url) {
    const detail = item.detail?.trim();
    return detail && inboxLine(detail, 72) === detail ? detail : item.reason;
  }
  const command = item.reason.match(/^PR checks failed:\s*(.*)/)?.[1];
  if (command === undefined) return item.reason;
  // The daemon sends the shell command. Prefer the script, module, or tool it invokes.
  const check = command.replace(/^(?:(?:cd|source|export|\.)\s+(?:"(?:\\.|[^"\\])*"|'[^']*'|\\.|[^"'\\;&])*(?:&&|;)\s*)+/, "");
  if (/^(?:cd|source|export|\.)(?:\s|$)/.test(check)) return "Checks failed";
  const invocation = check.replace(/^(?:uv run|uvx|npx|npm run|pnpm run)\s+/, "");
  const target = invocation.match(/^python(?:[\d.]*)?\s+(?:-m\s+)?([^\s]+)/)?.[1] ?? invocation.split(/\s+/, 1)[0];
  const name = target?.replace(/^["']|["']$/g, "").split(/[/\\]/).pop()?.replace(/\.(?:py|sh|exe|cmd|bat)$/i, "");
  return name && /^[\w.:-]+$/.test(name) && !name.startsWith("-") && name !== "None" ? `Checks failed: ${name}` : "Checks failed";
}

/* A short word for the kind, as a pill. */
export const KIND_SHORT: Record<string, string> = {
  doc: "Doc to read",
  review_requested: "needs your approval",
  changes_requested: "changes requested",
  signed_off: "ready to build",
  plan_paused: "building paused",
  plan_approved: "plan approved",
  plan_ship_ready: "ready to ship",
  plan_compare: "plan and code",
  plan_compared: "plan checked",
  plan_taken: "plan taken",
  plan_released: "plan released",
  plan_assigned: "assigned to you",
  plan_moved: "plan moved",
  plan_as_built: "plan updated",
  plan_admin_released: "plan released",
  part_ready: "ready to start",
  part_moved: "part moved",
  waiting: "waiting",
  permission: "permission",
  question: "question",
  paused: "paused",
  review: "review",
  merge_failed: "merge",
  pr_ready: "PR",
  pr_failed: "PR",
  pr_opened: "PR",
  github_review: "PR",
  proposed_checks: "checks",
  credentials: "login",
  login: "login",
  org_notice: "notice",
  provider_update: "update",
  org_blocked: "org policy",
  setup: "setup",
  idle_stopped: "idle",
  plan_offer: "plan first?",
  provider_switch: "provider",
  provider_switch_back: "provider",
  handover: "handover",
};

/* An item whose card opens a visual in its reader. A waiting plan opens the same way, and so does
   a plan whose build is paused by a new draft (plans.paused_inbox_items): its reader (PlanReader)
   has the steps (Ask for approval, Approve, Build, Discard draft), so no card builds on its own.
   A teammate's approval of the person's version (plans.approval_inbox_items) opens the reader too, and
   so does a comparison with the code (plans.comparison_inbox_items): the reader has its choices. */
export const PLAN_CARD_KINDS = ["plan", "plan_paused", "plan_approved", "plan_compare", "plan_compared"];
export const opensVisual = (item: InboxItemDTO): boolean => item.kind === "visual" || (PLAN_CARD_KINDS.includes(item.kind) && !!item.visual_id);

/* What is being asked, in a line the person can decide on. */
export function describeItem(item: InboxItemDTO): string {
  // A Team chat row (card c2): the message's words, else what happened.
  if (item.chat) return item.excerpt?.trim() || item.reason;
  switch (item.kind) {
    case "waiting":
      return "Waiting on your input in its terminal";
    case "permission": {
      // The request whole where the hook recorded it; else the prompt's own words.
      const p = item.permission;
      // A worker's own prompt, read by the engine: its sentence (who asks, for what, why).
      if (p?.via === "pane" && (item.detail || p.wording)) return (item.detail || p.wording)!;
      if (p?.target) return `Asks to run ${p.tool ? `${p.tool}: ` : ""}${p.target}`;
      return item.detail?.trim() || "Asks your permission";
    }
    case "question":
      return "Has a question for you";
    /* brindle stopped the session itself (budget, usage limit, credentials): the detail says why. */
    case "paused":
      return "brindle paused this session. Reply in it to continue";
    /* plans.paused_inbox_items: its reason says which draft holds which version. */
    case "plan_paused":
    case "plan_approved":
    case "plan_compare":
    case "plan_compared":
      return item.reason || kindLabel(item);
    case "review_requested":
    case "signed_off":
      return kindLabel(item);
    case "signoff_progress":
      return item.signoff ? `${item.signoff.signed} of ${item.signoff.required} approvals` : item.reason.replace(/ signed off$/i, " approvals");
    case "review":
      return item.reason === "to review" ? "Branch ready to review" : `Branch ${item.reason}`;
    case "merge_failed":
      return item.reason;
    /* brindle prepared the session's PR (service/inbox._pr_items): the person's Open PR is the only push. */
    case "pr_ready":
      return "PR ready";
    case "pr_failed":
      return failedPrTitle(item);
    case "pr_opened":
      return item.reason;
    case "proposed_checks": {
      const n = (item.detail ?? "").split("\n").filter(Boolean).length;
      return `Proposes ${n === 1 ? "a check command" : `${n} check commands`} for the repo (below)`;
    }
    case "credentials":
      return `${providerLabel(loginProvider(item))} needs a sign-in`;
    case "login":
      return "brindle's cloud sign-in expired";
    case "plan_offer":
      return "This looks big: plan it first?";
    case "provider_switch":
    case "provider_switch_back":
      return switchLine(offerOf(item), isNotice(item) ? "notice" : "offer");
    case "org_notice":
    /* An org Block, every request it stopped in one notice (service/inbox._org_blocks): "Blocked by <org> policy: <why>". */
    case "org_blocked":
      return item.reason;
    case "setup":
      // The engine's own words: what is wrong with brindle's setup on this computer.
      return item.reason;
    default:
      return item.reason;
  }
}

/* The inbox action that answers an item (POST /inbox/{id}/{action}); null
   when it is settled another way (a sign-in, in a terminal of the daemon's). */
export function primaryAction(item: InboxItemDTO): InboxAction | null {
  switch (item.kind) {
    case "question":
    case "waiting":
      return "answer";
    case "review":
      return "review";
    case "merge_failed":
      return "merge";
    case "proposed_checks":
      return "accept";
    case "org_notice":
      return "read";
    default:
      return null;
  }
}

/* A permission request the app can answer in place: the engine offers the
   provider's choices and names no reason it must be answered in the agent's
   own terminal (PermissionDTO.terminal). Else the way to it is "Go to it". */
export const answerable = (item: InboxItemDTO): boolean =>
  item.kind === "permission" && !!item.permission && !item.permission.terminal && (item.permission.choices ?? []).length > 0;

/* What a permission asks, in one readable line: the tool, then the command
   or path in mono, from the request the hook recorded (`target`), which is
   what a choice answers; or, for a prompt only the agent's terminal can
   take, the prompt's own words (its "$ command" line in mono). `whole` is
   the request in full: a choice is never made on a line the person can't
   read whole. */
export function permissionLine(item: InboxItemDTO): { lead: string | null; code: string | null; whole: string } {
  const p = item.permission;
  // A worker's own prompt (via "pane"): the engine's sentence is the line; the request in full under it.
  if (p?.via === "pane") return { lead: p.wording ?? null, code: null, whole: p.target ? `${p.tool ? `${p.tool}: ` : ""}${p.target}` : (item.detail ?? "") };
  if (p?.target) return { lead: p.tool ? `${p.tool}` : null, code: p.target, whole: `${p.tool ? `${p.tool}: ` : ""}${p.target}` };
  const words = (p?.wording ?? item.detail ?? "").trim();
  const first = words.split("\n").map((l) => l.trim()).find((l) => l && !/^[╭╰│─]/.test(l)) ?? describeItem(item);
  // The prompt's own command line, only where no choice is offered here (the answer goes in at its prompt).
  const code = answerable(item) ? undefined : words.split("\n").map((l) => l.trim()).find((l) => l.startsWith("$ "));
  return { lead: code ? first : null, code: code ? code.slice(2) : null, whole: words || first };
}

/* The body POST /inbox/{id}/permission takes: the request exactly as shown, and the choice. */
export const permissionAnswer = (item: InboxItemDTO, choice: string): Record<string, unknown> => ({
  request: item.permission?.request_id,
  digest: item.permission?.digest ?? null,
  choice,
});

/* An item the person can complete where it is listed (a permission answered
   from its choices, a provider's or brindle's own sign-in started), rather
   than in the review sheet. */
export const completable = (item: InboxItemDTO): boolean => item.kind === "credentials" || item.kind === "login" || answerable(item) || fixable(item);

/* A pause can't be dismissed (the engine refuses) or set aside: the session would stay stopped with nothing saying so. */
export const dismissible = (item: InboxItemDTO): boolean => item.kind !== "paused";

/* An item that needs a decision, not just a reply: the review sheet opens
   on it when its session is opened from the inbox. */
export const needsDecision = (item: InboxItemDTO): boolean => ["review", "merge_failed", "proposed_checks"].includes(item.kind);

/* The id POST /inbox/{id}/{action} takes: an org notice's notice_id, else the agent's. */
export const actionId = (item: InboxItemDTO) =>
  (["doc", "provider_update", "media_batch", "media_digest", "media_offer", "media_hosting_interest", "media_post_blocked", "github_review"].includes(item.kind) ? item.request_id : REVIEW_KINDS.includes(item.kind) ? `${item.doc ?? ""}` : item.kind === "org_notice" ? item.notice_id : item.agent_id) ?? "";

/* Stable across snapshots, so a new item can be told from one already seen.
   A setup item belongs to no agent: it is told by what it fixes; an org Block by what it says. */
export const itemKey = (item: InboxItemDTO) => {
  let id = actionId(item);
  if (opensVisual(item)) {
    // One session can have several independent notices and questions.
    id = item.visual_id ?? "";
  } else if (item.kind === "setup") {
    const consent = item.preflight;
    id = consent ? JSON.stringify([item.root_id, consent.id, consent.action?.body]) : item.fix ?? "";
  } else if (item.kind === "plan_ship_ready") {
    // One session can hold a plan after another: told apart by the plan.
    id = item.plan_id ?? id;
  } else if (item.kind === "org_blocked") {
    id = item.reason;
  } else if (isSentWork(item)) {
    id = item.request_id;
  } else if (isWaitingApproval(item)) {
    id = JSON.stringify([item.root_id, item.waiting_approval?.plan ?? item.doc]);
  } else if ((TEAM_ROW_KINDS.includes(item.kind) || item.chat) && item.item_key) {
    // A team row belongs to no agent: its Library key tells one design's progress, or one thread, from the next.
    id = item.item_key;
  }
  if (item.request_id && (isPlan(item) || item.kind === "plan_offer" || PLAN_CARD_KINDS.includes(item.kind))) {
    id = JSON.stringify([id, item.request_id]);
  }
  return `${item.kind}:${id}:${item.workspace_id ?? ""}`;
};

/* The daemon changes this token when the PR needs a new decision. */
export const prDecision = (item: InboxItemDTO) =>
  ["pr_opened", "pr_failed", "pr_ready"].includes(item.kind) ? item.request_id : undefined;

/* The version acted on can change under the same item key. */
export const itemDecision = (item: InboxItemDTO) => prDecision(item) ?? JSON.stringify([
  item.detail, item.reason, item.request_id, item.permission?.request_id,
  item.permission?.digest, item.plan_offer, item.excerpt,
]);

/* The groups the inbox can be filtered to, by kind. */
export const FILTERS: { key: string; label: string; kinds: string[] }[] = [
  { key: "questions", label: "Questions", kinds: ["question", "paused", "waiting"] },
  { key: "permissions", label: "Permissions", kinds: ["permission"] },
  { key: "plans", label: "Plans", kinds: ["plan_offer", "plan_paused", "plan_approved", "plan_compare", "plan_compared", "plan_ship_ready", ...OWNERSHIP_KINDS] },
  { key: "reviews", label: "Reviews", kinds: ["review", "merge_failed", "github_review"] },
  { key: "checks", label: "Checks", kinds: ["proposed_checks"] },
  { key: "docs", label: "Docs", kinds: ["doc", ...REVIEW_KINDS] },
  { key: "other", label: "Other", kinds: ["credentials", "login", "org_notice", "org_blocked", "setup", "idle_stopped", "provider_update"] },
];

export const filterOf = (item: InboxItemDTO) => FILTERS.find((f) => f.kinds.includes(item.kind))?.key ?? "other";

/* Keep a first-seen time for rows without a daemon timestamp. */
const firstSeen = new Map<string, number>();

export function seenAt(item: InboxItemDTO, now = Date.now()): number {
  if (item.created_at != null) return Math.min(item.created_at * 1000, now);
  const key = itemKey(item);
  const at = firstSeen.get(key);
  if (at !== undefined) return Math.min(at, now);
  firstSeen.set(key, now);
  return now;
}

/* The keys (itemKey, askKey) the Inbox page has already shown this person: what is
   not in it is new to them, and marked on the page until they leave it. */
const shown = new Set<string>();

export const shownKeys = (): Set<string> => new Set(shown);

export const markShown = (keys: Iterable<string>): void => {
  for (const key of keys) shown.add(key);
};

/* A held permission request, told apart within its group. */
export const askKey = (a: { agent_id: string; request_id: string }) => `ask:${a.agent_id}:${a.request_id}`;

/* What "new" is told by: a permission request by its own identity (the one a group holds
   has the same), anything else by itemKey. */
export const seenKey = (item: InboxItemDTO) => (item.kind === "permission" && item.agent_id && item.permission?.request_id ? askKey({ agent_id: item.agent_id, request_id: item.permission.request_id }) : itemKey(item));

/* Requests set aside with Later (UC-24), by seenKey (askKey for a held one). Kept only while the app runs
   and the request is in the inbox: a key can come back for another prompt (a window prompt's is its agent's,
   a pane's and some holds' its words'), which must offer its answers. */
const aside = new Set<string>();
export const isSetAside = (keys: string[]): boolean => keys.length > 0 && keys.every((k) => aside.has(k));
export function setAsideRequests(keys: string[], on: boolean): void {
  for (const k of keys) if (on) aside.add(k); else aside.delete(k);
}
export function pruneAside(live: Iterable<string>): void {
  const keep = new Set(live);
  for (const key of aside) if (!keep.has(key)) aside.delete(key);
}

/* Forget shown keys no longer live, so a returning one counts as new. `asks`
   picks which kind: askKey's, or the inbox items'. */
export function pruneShown(live: Iterable<string>, asks = false): void {
  const keep = new Set(live);
  for (const key of shown) if (key.startsWith("ask:") === asks && !keep.has(key)) shown.delete(key);
}

/* The live keys not in `before` (a shownKeys() taken when the page opened, kept to what is still live). */
export function unseenKeys(live: Iterable<string>, before: Set<string>): Set<string> {
  const keys = new Set(live);
  for (const key of before) if (!keys.has(key)) before.delete(key);
  return new Set([...keys].filter((k) => !before.has(k)));
}

/* Forget items no longer in the inbox, so a returning one counts as new. */
export function forgetGone(inbox: InboxItemDTO[]): void {
  const keys = new Set(inbox.map(itemKey));
  for (const key of firstSeen.keys()) if (!keys.has(key)) firstSeen.delete(key);
}
