/* A supervisor session's readiness for a PR and its diff, as the engine
   serves them (daemon/session_review.py), for the session's Review & open
   PR sheet (ReviewSheet.tsx) and, on an engine older than the goal's
   goal_phase, the goal panel's lifecycle (GoalPanel.goalPhase).

   Readiness is the engine's word alone: the app never judges a session
   ready from its own view of the milestones. GET /sessions/{root}/pr/
   readiness is read on mount and again whenever the bus says something of
   the session's changed (session.pr_ready when it flips, an edit from the
   sheet, autopilot activity, the PR job's end, or anything that leaves the
   store stale). An engine without the route, or a session the engine
   doesn't know, reads as unknown: the app then shows nothing of the flow.

   The diff comes with each file and hunk attributed to whoever wrote it;
   the app drops that (the person never sees which agent made what) and
   reshapes the files into screens/Branch/parseDiff's FileDiff, so the hunk
   logic (hunksOf, newSide, splice) is the one the review sheet has. */

import { useMemo, useSyncExternalStore } from "react";
import { type DaemonClient, type SessionDiff, type SessionFileDiff } from "../../api/client";
import type { BusEvent } from "../../api/events";
import { rootOf } from "../../store/overview";
import type { AppStore } from "../../store/store";
import { newSide, type FileDiff, type Hunk } from "../Branch/parseDiff";
import { answerWithin } from "../../lib/answerWithin";

export interface Readiness {
  /* unknown: not read yet, or the engine can't say (no route, no session). */
  state: "unknown" | "ready" | "not_ready";
  reasons: string[];
  /* The PR the person opened, and how many session commits aren't pushed to it yet. */
  pr: { url: string; unpushed: number } | null;
}

export const UNKNOWN: Readiness = { state: "unknown", reasons: [], pr: null };

export const isGoalActivity = (e: BusEvent): boolean => e.kind.startsWith("autopilot.");

/* A bus event after which the session's readiness is read again. */
export function concernsReadiness(e: BusEvent, root: string): boolean {
  if (e.root_id !== null && e.root_id !== root && e.agent_id !== root) return false;
  if (e.kind.startsWith("session.pr") || e.kind === "session.edited" || e.kind.startsWith("autopilot.")) return true;
  return (e.kind === "job.done" || e.kind === "job.failed") && (e.payload.job_kind === "session.pr" || e.payload.job_kind === "goal.check");
}

/* The event that says the session just became ready: the calm notice's cue. */
export const isReadyEvent = (e: BusEvent, root: string): boolean => e.kind === "session.pr_ready" && (e.root_id === root || e.agent_id === root);

const readinessReads = new WeakMap<AppStore, WeakMap<DaemonClient, Map<string, ReturnType<typeof createReadinessRead>>>>();
const queueEvents = new Set(["task.queued", "task.pending", "task.held", "task.cancelled", "task.started"]);

function sessionAgents(workspaces: ReturnType<AppStore["getState"]>["workspaces"], root: string) {
  const agents = workspaces.flatMap((ws) => ws.agents ?? []);
  // A snapshot can bring a moved checkout along with new, otherwise equal agent rows.
  const checkouts = new Map(workspaces.flatMap((ws) => (ws.agents ?? []).map((a) => [
    a.id, [ws.branch, ws.path, ws.ahead, ws.behind, ws.dirty],
  ])));
  const byId = new Map(agents.map((a) => [a.id, a]));
  return new Map(agents.filter((a) => {
    const top = byId.get(rootOf(agents, a.id)!)!;
    // The snapshot leaves out closed agents: a chain that ends at one may lead to this session.
    return top.id === root || (top.parent_id && !byId.has(top.parent_id));
  }).map((a) => [
    a.id, JSON.stringify([a.status, a.reported, a.window, a.tmux_server, a.deciding, checkouts.get(a.id)]),
  ]));
}

function createReadinessRead(client: DaemonClient, root: string, store: AppStore) {
  let state = UNKNOWN;
  let pending = false;
  let dirty = false;
  let generation = 0;
  let stop: (() => void) | undefined;
  const listeners = new Set<() => void>();
  const publish = (next: Readiness) => {
    if (dirty || !listeners.size) return;
    state = next;
    listeners.forEach((listener) => listener());
  };
  // `supersede` replaces the current request at once, such as one from before a reconnect.
  const reload = (supersede = false) => {
    if (!listeners.size) return;
    if (pending && !supersede) { dirty = true; return; }
    pending = true;
    dirty = false;
    const mine = ++generation;
    void answerWithin(client.prReadiness(root)).then(
      (got) => {
        if (mine === generation) publish({ state: got.ready ? "ready" : "not_ready", reasons: got.reasons ?? [], pr: got.pr ?? null });
      },
      () => { if (mine === generation) publish(UNKNOWN); },
    ).finally(() => {
      if (mine !== generation) return;
      pending = false;
      if (dirty) reload();
    });
  };
  const start = () => {
    const checkoutOf = (workspaces: ReturnType<AppStore["getState"]>["workspaces"]) =>
      workspaces.find((ws) => ws.agents?.some((a) => a.id === root));
    let seen = store.getState().lastEventId;
    let { stale, eventGap, connectionOpens } = store.getState();
    let workspaces = store.getState().workspaces;
    let checkout = checkoutOf(workspaces);
    let members = sessionAgents(workspaces, root);
    const unsubscribe = store.subscribe(() => {
      const s = store.getState();
      let changed = (s.stale && !stale) || s.eventGap !== eventGap;
      if (s.workspaces !== workspaces) {
        // Git messages replace workspace metadata but keep the agent arrays.
        if (s.workspaces.length !== workspaces.length || s.workspaces.some((ws, i) => ws.agents !== workspaces[i].agents)) {
          const nextMembers = sessionAgents(s.workspaces, root);
          changed ||= nextMembers.size !== members.size || [...nextMembers].some(([id, status]) => members.get(id) !== status);
          members = nextMembers;
        }
        changed ||= s.workspaces.some((ws, i) => ws !== workspaces[i]
          && ws.agents === workspaces[i]?.agents
          && ws.agents?.some((a) => members.has(a.id)));
        workspaces = s.workspaces;
        const next = checkoutOf(workspaces);
        // The checkout can move without changing its counts (for example, a rewritten commit).
        changed ||= next?.id !== checkout?.id || next?.branch !== checkout?.branch
          || (next !== checkout && next?.agents === checkout?.agents);
        checkout = next;
      }
      if (s.lastEventId !== seen) {
        const fresh = s.recent.filter((e) => e.id > seen);
        seen = s.lastEventId;
        changed ||= fresh.some((e) => {
          if (concernsReadiness(e, root)) return true;
          if (!queueEvents.has(e.kind)) return false;
          if (e.root_id !== null) return e.root_id === root;
          const caller = e.payload.caller_id ?? e.agent_id;
          if (typeof caller !== "string" || members.has(caller)) return true;
          // An omitted or hidden caller cannot be attributed safely from the snapshot.
          return !workspaces.some((ws) => ws.agents?.some((a) => a.id === caller));
        });
      }
      const reconnected = s.connectionOpens !== connectionOpens;
      ({ stale, eventGap, connectionOpens } = s);
      if (changed || reconnected) reload(reconnected);
    });
    reload();
    return unsubscribe;
  };
  return {
    snapshot: () => state,
    reload: () => reload(true),
    subscribe: (listener: () => void) => {
      listeners.add(listener);
      if (listeners.size === 1) stop = start();
      else if (!pending) reload();
      return () => {
        listeners.delete(listener);
        if (!listeners.size) {
          stop?.();
          stop = undefined;
          generation++;
          pending = dirty = false;
          state = UNKNOWN;
        }
      };
    },
  };
}

export function usePrReadiness(client: DaemonClient, root: string, store: AppStore): Readiness & { reload(): void } {
  const read = useMemo(() => {
    let clients = readinessReads.get(store);
    if (!clients) readinessReads.set(store, clients = new WeakMap());
    let reads = clients.get(client);
    if (!reads) clients.set(client, reads = new Map());
    let entry = reads.get(root);
    if (!entry) reads.set(root, entry = createReadinessRead(client, root, store));
    return entry;
  }, [client, root, store]);
  const state = useSyncExternalStore(read.subscribe, read.snapshot);
  return useMemo(() => ({ ...state, reload: read.reload }), [state, read]);
}

const STATUS: Record<string, FileDiff["status"]> = { A: "added", D: "deleted", R: "renamed" };

/* The engine's file, as the review sheet's hunk logic reads it (no blob:
   an edit is pinned to the file as read from the session's checkout). */
export function toFileDiff(f: SessionFileDiff): FileDiff {
  const lines = f.hunks.flatMap((h) => h.text.split("\n"));
  while (lines.at(-1) === "") lines.pop();
  return {
    path: f.path,
    oldPath: f.old_path ?? null,
    status: STATUS[f.status?.[0] ?? ""] ?? "modified",
    added: lines.filter((l) => l.startsWith("+")).length,
    removed: lines.filter((l) => l.startsWith("-")).length,
    binary: f.binary,
    lines,
    blob: null,
  };
}

/* Whether the diff's hunk still describes the file as the checkout has it:
   the hunk's new side is the file's lines from its new start. A hunk that
   doesn't match (the file moved on between the diff and the file being
   read) must not be spliced into the file: the diff is read again. */
export function hunkMatches(content: string, file: FileDiff, hunk: Hunk): boolean {
  const lines = (content.endsWith("\n") ? content.slice(0, -1) : content).split("\n");
  const expected = newSide(file, hunk);
  if (hunk.newStart - 1 + expected.length > lines.length && expected.length > 0) return false;
  return expected.every((line, i) => lines[hunk.newStart - 1 + i] === line);
}

export interface SessionDiffState {
  diff: SessionDiff | null;
  files: FileDiff[];
  error: string | null;
  /* The engine said the session isn't ready after all: its reasons. */
  notReady: string[] | null;
  reload(): void;
}

export { useSessionDiff } from "./sessionDiff";
