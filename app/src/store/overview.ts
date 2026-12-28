/* How a session and its agents read at a glance, from what the daemon
   serves: the session rows (GET /sessions), the snapshot's agents and the
   liveness sweep (the store), and the inbox. Shared by the sidebar's tree,
   the Sessions screen and the session view, so a status means the same
   thing everywhere. */

import type { BusEvent } from "../api/events";
import type { AgentDTO, InboxItemDTO, SessionDTO, WorkspaceDTO } from "../api/schema";

/* GET /sessions lists a failed root with the paused ones (brindle/sessions.py);
   the app tells them apart. */
export const isPaused = (s: SessionDTO) => s.status === "paused" || s.status === "failed";
export const isFailed = (s: SessionDTO) => s.status === "failed";

/* Whether a listed session is paused now, as the session bar, the sidebar row and the goal panel
   all read it: its row says so, or its root agent in the snapshot does. The row is refetched after
   events while the snapshot follows them, so it can trail a pause (a native runner stopped on a
   sign-in failure); a root whose pane is gone is still paused. A row being brought back (resuming)
   keeps its word. */
export const pausedNow = (session: SessionDTO, root: Pick<AgentDTO, "status"> | null | undefined): boolean =>
  isPaused(session) || (root?.status === "paused" && session.status !== "resuming");

const STOPPED = new Set(["paused", "done", "failed", "exited"]);

/* Engine records kept for history must never become stopped worker rows. */
export const isPastWorker = (a: AgentDTO): boolean => a.dismissed_at != null || a.status === "rewound";

/* Every agent a session started, at any depth (by parent_id). */
export function descendants(agents: AgentDTO[], rootId: string): AgentDTO[] {
  const out: AgentDTO[] = [];
  const seen = new Set([rootId]);
  for (let frontier = [rootId]; frontier.length > 0; ) {
    const next = agents.filter((a) => a.parent_id && frontier.includes(a.parent_id) && !seen.has(a.id));
    for (const a of next) seen.add(a.id);
    out.push(...next);
    frontier = next.map((a) => a.id);
  }
  return out;
}

/* The workers still at work under a session, as brindle/sessions.py live()
   counts them: not interactive, not stopped, and alive. */
export function liveWorkers(members: AgentDTO[], alive: Record<string, boolean>): number {
  return members.filter((a) => !isPastWorker(a) && a.mode !== "interactive" && !STOPPED.has(a.status) && alive[a.id] !== false).length;
}

/* A list's agents by id, built once: callers ask rootOf about every agent of one list. */
const indexes = new WeakMap<AgentDTO[], Map<string, AgentDTO>>();
function indexOf(agents: AgentDTO[]): Map<string, AgentDTO> {
  let byId = indexes.get(agents);
  if (!byId) indexes.set(agents, byId = new Map(agents.map((a) => [a.id, a])));
  return byId;
}

/* The session an agent belongs to: the top of its parent chain in the
   snapshot (itself when it has no parent), or null when it isn't in it.
   `hidden` (store/sessions.tsx) carries the parents of agents the snapshot
   leaves out (closed ones), so the chain crosses them, as the sidebar's
   tree does. `agents` is not changed after the first call. */
export function rootOf(agents: AgentDTO[], id: string, hidden: Record<string, string | null> = {}): string | null {
  const byId = indexOf(agents);
  const seen = new Set<string>();
  const start = byId.get(id);
  if (!start) return null;
  let current: AgentDTO = start;
  while (current.parent_id && !seen.has(current.id)) {
    seen.add(current.id);
    let next: string | null = current.parent_id;
    while (next !== null && !byId.has(next) && next in hidden && !seen.has(next)) {
      seen.add(next);
      next = hidden[next];
    }
    const parent: AgentDTO | undefined = next === null ? undefined : byId.get(next);
    if (!parent) break;
    current = parent;
  }
  return current.id;
}

/* The inbox items that concern any of `ids`. */
export const needsYou = (inbox: InboxItemDTO[], ids: Set<string>): InboxItemDTO[] =>
  inbox.filter((i) => i.agent_id != null && ids.has(i.agent_id));

/* What to call an agent's state: locked, exited, or its status. */
export function agentState(agent: AgentDTO, alive: boolean | undefined): string {
  if (agent.locked) return `locked by ${agent.locked}`;
  if (alive === false) return "exited";
  return agent.status;
}

/* The CLI sidebar's vocabulary for an agent's row (brindle/watch.py
   STATUS_LABEL and STATUS_STYLE, service/inbox.py needs_you): a glyph, a
   label and a style, the same here so a row reads the same in both. */
export type CliStyle = "busy" | "ok" | "alert" | "bad" | "dim" | "normal";

export interface CliStatus {
  glyph: string;
  label: string;
  style: CliStyle;
  /* The row needs a person (a "◆" row in the CLI). */
  needs: boolean;
}

const STATUS_LABEL: Record<string, [string, string, CliStyle]> = {
  processing: ["●", "working", "busy"],
  starting: ["◌", "starting up", "busy"],
  idle: ["○", "idle", "ok"],
  waiting: ["◆", "needs you", "alert"],
  failed: ["◆", "credentials need attention", "alert"],
  exited: ["✕", "stopped", "bad"],
  paused: ["‖", "paused", "dim"],
  done: ["✓", "done", "ok"],
};

/* A "waiting" agent whose permission request brindle or its supervisor still decides (AgentDTO.deciding). */
const DECIDING = "permission being decided";

const isWorker = (a: AgentDTO) => !!a.parent_id && a.mode !== "review";

type ReviewFields = Pick<WorkspaceDTO, "review" | "review_state" | "asking" | "autopilot">;

/* service/inbox.py awaiting_review: how a worker that reported and hasn't
   been approved yet reads, or null. */
export function awaitingReview(a: AgentDTO, ws: ReviewFields): string | null {
  if (!isWorker(a) || !a.reported || a.status === "processing" || a.status === "starting") return null;
  if (ws.review_state && !ws.review_state.startsWith("approved")) return ws.review_state;
  if (ws.review === "approved") return null;
  return ws.review === "changes" ? "changes requested" : "to review";
}

/* Review states that move on by themselves (pipeline.review_state): checks, a reviewer, or its turn for one. */
const MOVES_ON = /^(waiting for checks|checks (running|waiting for room)|reviewer running|pending$)/;
export const MERGE_WITH_SUPERVISOR = "merge with supervisor";

/* service/inbox.py needs_you: why a person must act on the agent's row, or null. With autopilot the supervisor
   reviews, unless the engine says it needs the person ("needs you: ..."). */
export function needsYouReason(a: AgentDTO, ws: ReviewFields): string | null {
  if (a.status === "waiting" && !a.deciding) return "needs you";
  if (a.status === "failed") return "credentials need attention";
  if (ws.asking === a.id) return "has a question";
  const review = awaitingReview(a, ws);
  if (!review || review === MERGE_WITH_SUPERVISOR || MOVES_ON.test(review)) return null;
  return !ws.autopilot || review.startsWith("needs you:") || review.startsWith("merge failed:") ? review : null;
}

/* The status its row reads by: stopped on a refused sign-in, it waits on the person like one at a prompt.
   Any other failure, or one with no reason given (an older brindle), stays stopped. A permission still being
   decided for it is part of its work. */
export const shownStatus = (a: Pick<AgentDTO, "status" | "failed_why" | "deciding">): string =>
  a.status === "failed" && a.failed_why === "auth" ? "waiting" : a.status === "waiting" && a.deciding ? "processing" : a.status;

/* Reported, with nothing left to review: whatever its process does now, its work is over. */
export const isFinished = (a: AgentDTO, ws: ReviewFields): boolean =>
  a.status === "done" || (!!a.reported && !["processing", "starting", "waiting"].includes(a.status) && ws.asking !== a.id && !awaitingReview(a, ws));

/* The agent's row as the CLI draws it: "● working", "◆ needs you", "◇ to review" ... */
export function cliStatus(a: AgentDTO, ws: ReviewFields, alive?: boolean): CliStatus {
  if (a.locked) return { glyph: "·", label: `locked by ${a.locked}`, style: "dim", needs: false };
  const status = alive === false && !STOPPED.has(a.status) ? "exited" : a.status;
  let [glyph, label, style] = STATUS_LABEL[status] ?? ["·", status, "normal" as CliStyle];
  if (status === "waiting" && a.deciding) [glyph, label, style] = ["◌", DECIDING, "busy"];
  if (status === "idle" && a.reported) [glyph, label] = ["✓", "done"];
  // A prompt whose process is gone can't be answered.
  const reason = status === "exited" && a.status === "waiting" ? null : needsYouReason(a, ws);
  if (reason) return { glyph: "◆", label: reason, style: "alert", needs: true };
  const review = awaitingReview(a, ws);
  if (review) return { glyph: "◇", label: review, style: "dim", needs: false };
  return { glyph, label, style, needs: false };
}

/* The CLI's styles in the app's palette. */
export const CLI_INK: Record<CliStyle, string> = {
  busy: "text-work",
  ok: "text-pass",
  alert: "text-ink",
  bad: "text-fail",
  dim: "text-ink-3",
  normal: "text-ink-2",
};

/* The provider's name as the session bar reads it: the CLI, not the model. */
export const PROVIDER_NAME: Record<string, string> = {
  claude: "Claude Code",
  codex: "Codex",
  antigravity: "Antigravity",
  opencode: "OpenCode",
  native: "Native model",
  shell: "Shell",
  subagent: "Subagent",
};
export const providerName = (provider: string): string => PROVIDER_NAME[provider] ?? provider;

/* What an agent is called where there is no room for its id: what it works
   on, the tail of its branch ("desktop/ux-revamp" → "ux revamp"), or, for
   an agent in the same workspace as its parent (a reviewer, a helper), its
   profile. The supervisor is "brindle". The id stays for hover and detail. */
export function agentName(workspaces: WorkspaceDTO[], id: string): string {
  const entries = workspaces.flatMap((ws) => (ws.agents ?? []).map((agent) => ({ agent, ws })));
  const mine = entries.find((e) => e.agent.id === id);
  if (!mine) return id;
  if (!mine.agent.parent_id) return "brindle";
  const parent = entries.find((e) => e.agent.id === mine.agent.parent_id);
  if (parent && parent.ws.id === mine.ws.id) return mine.agent.profile;
  return branchName(mine.ws.branch);
}

export const branchName = (branch: string) => (branch.split("/").pop() ?? branch).replace(/[-_]+/g, " ");

/* A bus event about an agent, in words (without the agent's name). */
export function eventPhrase(e: BusEvent): string {
  const p = e.payload;
  switch (e.kind) {
    case "agent.status":
      return typeof p.status === "string" ? (p.status === "waiting" ? (p.deciding ? DECIDING : "waiting on you") : `is ${p.status}`) : "changed status";
    case "agent.result":
      return "reported its result";
    case "message.queued":
      return "got your message";
    case "review.submitted":
      return "review submitted";
    case "job.progress":
      return typeof p.text === "string" ? p.text : "working";
    case "job.done":
      return typeof p.job_kind === "string" ? `${p.job_kind} done` : "job done";
    case "job.failed":
      return typeof p.job_kind === "string" ? `${p.job_kind} failed` : "job failed";
    default:
      return e.kind.replace(/\./g, " ");
  }
}

/* The newest thing the stream reported about one agent, with its age; null
   when nothing has come in since the app opened. */
export function agentActivity(recent: BusEvent[], id: string, now = Date.now() / 1000): string | null {
  const last = [...recent].reverse().find((e) => e.agent_id === id);
  if (!last) return null;
  const ago = formatAge(now - last.ts);
  return `${eventPhrase(last)} · ${ago === "just now" ? ago : `${ago} ago`}`;
}

/* The latest thing that happened in a session, in a line: the newest bus
   event about one of its agents, or failing that what its busiest agent is
   doing now. `name` says what to call an agent. */
export function activityLine(recent: BusEvent[], members: AgentDTO[], name: (id: string) => string = (id) => id, now = Date.now() / 1000): string {
  const ids = new Set(members.map((a) => a.id));
  const last = [...recent].reverse().find((e) => e.agent_id && ids.has(e.agent_id));
  if (last) {
    const ago = formatAge(now - last.ts);
    return `${name(last.agent_id!)} ${eventPhrase(last)} · ${ago === "just now" ? ago : `${ago} ago`}`;
  }
  const busy = members.find((a) => a.status === "processing" || a.status === "starting") ?? members.find((a) => a.status === "waiting");
  if (busy) {
    const forHow = busy.status_since != null ? ` for ${formatAge(now - busy.status_since).replace("just now", "a moment")}` : "";
    return `${name(busy.id)} ${busy.status === "waiting" ? (busy.deciding ? DECIDING : "waiting on you") : busy.status}${forHow}`;
  }
  return "all quiet";
}

/* "just now", "4m", "3h", "2d" for an age in seconds. */
export function formatAge(seconds: number): string {
  if (seconds < 60) return "just now";
  if (seconds < 3600) return `${Math.floor(seconds / 60)}m`;
  if (seconds < 86400) return `${Math.floor(seconds / 3600)}h`;
  return `${Math.floor(seconds / 86400)}d`;
}

/* A session's age line: how long since it started, or since it paused. */
export function sessionAge(session: SessionDTO, now = Date.now() / 1000): string {
  const paused = isPaused(session);
  const age = formatAge(now - (paused ? (session.status_since ?? session.created_at) : session.created_at));
  if (paused) return `${session.status} ${age} ago`;
  return age === "just now" ? "started just now" : `started ${age} ago`;
}
