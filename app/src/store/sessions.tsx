/* The sessions the daemon knows, for the whole app: every repo (GET /repos)
   and each repo's live, paused and failed sessions (GET /sessions), fetched
   whole and refetched after changes to the lists, on (re)connect, after a
   resnapshot, when a listed root's liveness changes, and on demand after an
   action's ack (a reply is an acknowledgement, not the new state). A live
   session's status, branch, workers and needs-you count come from the
   store's snapshot, which the event stream keeps current; this feed is only
   the list of sessions and which repo each belongs to. */

import { createContext, useCallback, useContext, useEffect, useMemo, useRef, useState, type ReactNode } from "react";
import { DaemonError, type DaemonClient, type Repo } from "../api/client";
import type { BusEvent } from "../api/events";
import type { AgentDTO, SessionDTO, WorkspaceDTO } from "../api/schema";
import type { Route } from "../routes";
import { sessionTree, unknownAncestors, type AgentNode, type Hidden } from "../screens/Session/tree";
import { isFailed, isPastWorker, isPaused } from "./overview";
import { BusyReads } from "./store";
import { useAppState, useStore } from "./useStore";
import { startupStep } from "../api/startup";

export interface SessionsFeed {
  /* null until the first load answers. */
  repos: Repo[] | null;
  /* Repo root → its sessions, live ones first (routes_read.list_sessions). */
  sessions: Record<string, SessionDTO[]>;
  /* The last failed load's message; the last lists stay, once loaded. */
  error: string | null;
  /* Reads the lists again (one begun after the call); true when that read answered and was applied. */
  reload(): Promise<boolean>;
  /* The repo a session root belongs to, as the list gave it. */
  repoOf(root: string): string | null;
  /* The session row for a root, from any repo. */
  find(root: string): SessionDTO | null;
  /* Agents the snapshot leaves out (closed) whose running children stay in
     it: each one's own parent, so they hang under the session still
     (screens/Session/tree.ts sessionTree). */
  hidden: Hidden;
  /* Closes a whole session (POST /sessions/{root}/close): it leaves the
     lists at once, before the engine answers; a refusal brings it back
     and says so in closeError. */
  close(root: string): Promise<void>;
  /* The last close the engine refused, in words; null once another goes. */
  closeError: string | null;
  /* Names a session (POST /sessions/{root}/rename; empty clears the name) and
     reloads the lists, so every place the session is listed shows it. */
  rename(root: string, name: string): Promise<void>;
  /* Where the view goes once `root` is closed: the next live session in
     the sidebar's order (else the one before it), else the Inbox. */
  after(root: string): Route;
}

const message = (e: unknown) => (e instanceof Error ? e.message : String(e));

function affectsSessionLists(event: BusEvent): boolean {
  switch (event.kind) {
    case "job.progress":
    case "local_models.job":
    case "chat.changed":
    case "message.queued":
      return false;
    case "agent.status":
    case "agent.pane_registered":
    case "agent.closed":
      // A root can enter or leave the lists. A worker with a known root cannot.
      return !event.root_id || !event.agent_id || event.root_id === event.agent_id;
    default:
      return true;
  }
}

/* Top-level agents as the snapshot has them, still part of a session (not closed, not done). Only the
   ones a list named a session are ever read from it. */
function snapshotRoots(workspaces: WorkspaceDTO[]): Map<string, AgentDTO> {
  return new Map(workspaces.flatMap((ws) => ws.agents ?? [])
    .filter((a) => !a.parent_id && !isPastWorker(a) && a.status !== "done")
    .map((a) => [a.id, a]));
}

export const SessionsContext = createContext<SessionsFeed | null>(null);
export const SessionNavigation = createContext<(root: string, back: () => void) => void>((_, back) => back());

export function useSessions(): SessionsFeed {
  const feed = useContext(SessionsContext);
  if (!feed) throw new Error("useSessions needs a <SessionsProvider>");
  return feed;
}

export const busy = (status: string) => status === "processing" || status === "starting";

/* Inbox and Sessions count the same work. A failed supervisor can still have busy workers. */
export function useWorkingCounts() {
  const { sessions, hidden } = useSessions();
  const workspaces = useAppState((s) => s.workspaces);
  const alive = useAppState((s) => s.alive);
  return useMemo(() => {
    let agents = 0;
    let roots = 0;
    const visit = ({ agent, children }: AgentNode) => {
      if (busy(agent.status) && alive[agent.id] !== false) agents++;
      children.forEach(visit);
    };
    for (const session of Object.values(sessions).flat()) {
      if (session.status === "paused") continue;
      const tree = sessionTree(workspaces, session.id, hidden);
      if (!tree) continue;
      const before = agents;
      if (isFailed(session)) tree.children.forEach(visit);
      else visit(tree);
      if (agents > before) roots++;
    }
    return { agents, sessions: roots };
  }, [sessions, hidden, workspaces, alive]);
}

/* Closing a session, one click and nothing asked: the view moves on (the
   next session, else the Inbox) and the session leaves the sidebar at once.
   Without a feed (a screen alone in a test) there is nothing to close with. */
export function useCloseSession(navigate: ((route: Route) => void) | undefined): ((root: string) => void) | undefined {
  const feed = useContext(SessionsContext);
  const close = useCallback(
    (root: string) => {
      if (!feed || !navigate) return;
      navigate(feed.after(root));
      void feed.close(root);
    },
    [feed, navigate],
  );
  return feed && navigate ? close : undefined;
}

/* `client` null: no engine to ask (a plain browser tab); the feed stays empty. */
export function SessionsProvider({ client, children }: { client: DaemonClient | null; children: ReactNode }) {
  const [repos, setRepos] = useState<Repo[] | null>(null);
  const [sessions, setSessions] = useState<Record<string, SessionDTO[]>>({});
  const [error, setError] = useState<string | null>(null);
  // Only the newest load applies its result: an older one finishing late is dropped.
  const latest = useRef(0);
  const store = useStore();
  const storeNow = useRef(store);
  storeNow.current = store;
  const busy = useRef(new BusyReads(() => storeNow.current.getState()));
  // One load out at a time: the stream replays its backlog an event at a time
  // (at launch, after a reconnect), and a load per event, all at once, once
  // took every file descriptor the app's shell had (each request is a
  // connection to the daemon). Asked again while one is out, it runs once more after.
  const loading = useRef<Promise<boolean> | null>(null);
  const again = useRef(false);
  // Sessions being closed: out of the lists from the click until the engine's
  // own list, asked for after the close succeeded, has answered (a failed
  // refresh keeps the old lists, which still have them). A refused close
  // brings its session back.
  const [closing, setClosing] = useState<ReadonlySet<string>>(new Set());
  // Closed roots → the newest load started before the engine said so: only a later load settles them.
  const closedAt = useRef(new Map<string, number>());
  // Each row the lists last had, by root, with its repo. A list read in the moment between a chat
  // exiting and its session pausing has the session in neither its live nor its paused list; while
  // the snapshot still holds its root, its last row stays (its dot follows the snapshot), not gone from the
  // sidebar under the person until the next read.
  const known = useRef(new Map<string, { repo: string; row: SessionDTO }>());

  /* "waiting": answered busy, and loads again once the lane that refused it frees. */
  const load = useCallback(async (): Promise<boolean | "waiting"> => {
    if (!client) return false;
    const seq = ++latest.current;
    const lanes = busy.current.mark();
    try {
      const found = await client.repos();
      const lists = await Promise.all(found.map((r) => client.sessions(r.repo_root)));
      if (seq !== latest.current) return false;
      busy.current.clear();
      const held = snapshotRoots(storeNow.current.getState().workspaces);
      // A session closed since is never kept: not from a read begun before its close (still listing
      // it), nor carried on by a later one while the snapshot still has its root.
      const closed = closedAt.current;
      const listed = new Map(found.flatMap((r, i) => lists[i].filter((row) => !closed.has(row.id)).map((row) => [row.id, { repo: r.repo_root, row }] as const)));
      for (const [id, was] of known.current) {
        if (!listed.has(id) && !closed.has(id) && held.has(id) && found.some((r) => r.repo_root === was.repo)) listed.set(id, was);
      }
      known.current = listed;
      const next = Object.fromEntries(found.map((r, i) => [r.repo_root, lists[i]]));
      // These JSON DTOs come back as new objects even when every row is unchanged.
      setRepos((old) => JSON.stringify(old) === JSON.stringify(found) ? old : found);
      setSessions((old) => JSON.stringify(old) === JSON.stringify(next) ? old : next);
      setError(null);
      startupStep("sessions_feed");
      const settled = [...closedAt.current].filter(([, at]) => seq > at).map(([root]) => root);
      if (settled.length > 0) {
        for (const root of settled) closedAt.current.delete(root);
        setClosing((c) => new Set([...c].filter((root) => !settled.includes(root))));
      }
      return true;
    } catch (e) {
      if (seq !== latest.current) return false;
      // Busy: the lists shown stay, with no error; they load again once the lane that refused them
      // frees (at once if it already has).
      const held = busy.current.hold(e, lanes);
      if (held === "error") setError(message(e));
      else if (held === "again") again.current = true;
      return held === "wait" ? "waiting" : false;
    }
  }, [client]);

  const reload = useCallback((): Promise<boolean> => {
    if (loading.current) {
      again.current = true;
      return loading.current;
    }
    const run = (async () => {
      let ok = false;
      try {
        do {
          again.current = false;
          const loaded = await load();
          ok = loaded === true;
          // Held on a busy lane: what came in meanwhile loads once the lane frees, not refused again now.
          if (loaded === "waiting") break;
        } while (again.current);
        return ok;
      } finally {
        loading.current = null;
      }
    })();
    loading.current = run;
    return run;
  }, [load]);

  // Listen at dispatch so a list-changing event still counts when a large
  // batch of later messages arrives before React renders.
  useEffect(() => {
    let { recent, eventGap } = store.getState();
    return store.subscribe(() => {
      const next = store.getState();
      const event = recent === next.recent ? undefined : next.recent.at(-1);
      const gap = eventGap !== next.eventGap;
      recent = next.recent;
      eventGap = next.eventGap;
      if ((gap || (event && affectsSessionLists(event))) && !busy.current.holding) void reload();
    });
  }, [store, reload]);

  const connection = useAppState((s) => s.connection);
  const readsFree = useAppState((s) => s.readsFree);
  // A session's chat can also exit with no bus event, only a liveness change
  // (sessions.live drops a root whose process is gone): watch the listed roots'.
  const roots = Object.values(sessions).flatMap((list) => list.map((s) => s.id));
  const rootsAlive = useAppState((s) => roots.map((id) => `${id}:${s.alive[id] ?? "?"}`).join(","));
  // Not while they wait on a busy lane: they would only be refused again (a new client loads anyway).
  const loader = useRef(reload);
  useEffect(() => {
    const fresh = reload !== loader.current;
    loader.current = reload;
    if (fresh || !busy.current.holding) void reload();
  }, [reload, connection, rootsAlive]);
  // Lists the daemon answered busy load again when their lane frees, and not for another lane's; or
  // when a new events connection opens, which only says a lane is free for reads it saw refused.
  const opens = useAppState((s) => s.connectionOpens);
  useEffect(() => {
    if (busy.current.freed()) void reload();
  }, [reload, readsFree, opens]);

  // A closed agent leaves the snapshot but its running children stay: look up
  // its own parent so they hang under the session still. A lookup that fails
  // for any reason but not_found is left unresolved and tried again with the
  // next snapshot (a refresh, a reconnect, the next event).
  const workspaces = useAppState((s) => s.workspaces);
  const [hidden, setHidden] = useState<Hidden>({});
  useEffect(() => {
    if (!client) return;
    const missing = unknownAncestors(workspaces, hidden);
    if (missing.length === 0) return;
    let current = true;
    void Promise.all(
      missing.map((id) =>
        client.agent(id).then(
          (a): [string, string | null] => [id, a.parent_id ?? null],
          // Killed: no record left to follow.
          (e): [string, null] | null => (e instanceof DaemonError && e.code === "not_found" ? [id, null] : null),
        ),
      ),
    ).then((found) => {
      const known = found.filter((f) => f !== null);
      if (current && known.length > 0) setHidden((h) => ({ ...h, ...Object.fromEntries(known) }));
    });
    return () => {
      current = false;
    };
  }, [client, workspaces, hidden]);

  const [closeError, setCloseError] = useState<string | null>(null);
  const heldRoots = useMemo(() => snapshotRoots(workspaces), [workspaces]);
  const shown = useMemo(() => {
    const listed = new Set(Object.values(sessions).flat().map((s) => s.id));
    const kept = [...known.current].filter(([id, { repo }]) => !listed.has(id) && heldRoots.has(id) && sessions[repo]);
    // Unchanged lists keep their identity: the snapshot changes with every event.
    if (kept.length === 0 && closing.size === 0) return sessions;
    const out = Object.fromEntries(Object.entries(sessions).map(([repo, list]) => [repo, [...list]]));
    for (const [, { repo, row }] of kept) out[repo].push(row);
    return Object.fromEntries(Object.entries(out).map(([repo, list]) => [repo, list.filter((s) => !closing.has(s.id))]));
  }, [sessions, closing, heldRoots]);
  const close = useCallback(
    async (root: string) => {
      if (!client) return;
      setCloseError(null);
      setClosing((c) => new Set([...c, root]));
      try {
        await client.closeSession(root);
      } catch (e) {
        setClosing((c) => new Set([...c].filter((id) => id !== root)));
        setCloseError(`Couldn't close ${root}: ${message(e)}`);
        return;
      }
      // Closed: hidden until a list asked for from now on answers (load settles it), and never kept.
      closedAt.current.set(root, latest.current);
      known.current.delete(root);
      await reload();
    },
    [client, reload],
  );

  const rename = useCallback(
    async (root: string, name: string) => {
      if (!client) return;
      await client.renameSession(root, name);
      await reload();
    },
    [client, reload],
  );

  const feed = useMemo<SessionsFeed>(
    () => ({
      repos,
      sessions: shown,
      error,
      reload,
      repoOf: (root) => Object.entries(shown).find(([, list]) => list.some((s) => s.id === root))?.[0] ?? null,
      find: (root) => Object.values(shown).flat().find((s) => s.id === root) ?? null,
      hidden,
      close,
      closeError,
      rename,
      after: (root) => {
        // The sidebar's order: repo by repo, each repo's live sessions.
        const live = (repos ?? []).flatMap((r) => (shown[r.repo_root] ?? []).filter((s) => !isPaused(s)).map((s) => ({ root: s.id, repo: r.repo_root })));
        const at = live.findIndex((s) => s.root === root);
        const rest = live.filter((s) => s.root !== root);
        const next = at < 0 ? rest[0] : (rest[at] ?? rest[at - 1]);
        return next ? { screen: "session", root: next.root, repo: next.repo, agent: next.root } : { screen: "inbox" };
      },
    }),
    [repos, shown, error, reload, hidden, close, closeError, rename],
  );
  return <SessionsContext.Provider value={feed}>{children}</SessionsContext.Provider>;
}
