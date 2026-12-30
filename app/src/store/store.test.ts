import { describe, expect, it, vi } from "vitest";
import type { BusEvent, StreamMessage } from "../api/events";
import type { AppUpdateStatus, AppUpdates } from "../api/tauri";
import { waitingCount, watchAppUpdates } from "./appUpdates";
import { cliStatus } from "./overview";
import { RECENT_EVENTS, createAppStore, initialState, reduce, type AppState } from "./store";
import { question, root, waiting, worker } from "../test/fixtures";

const loaded: AppState = { ...initialState, workspaces: [root, worker], inbox: [question, waiting], alive: { sup1: true, w1: true } };

const event = (kind: string, fields: Partial<BusEvent> = {}): BusEvent => ({
  type: "event",
  id: 7,
  ts: 200,
  kind,
  repo_root: "/home/u/proj",
  root_id: "sup1",
  agent_id: null,
  workspace_id: null,
  task_id: null,
  payload: {},
  ...fields,
});

const agentOf = (s: AppState, id: string) => s.workspaces.flatMap((ws) => ws.agents ?? []).find((a) => a.id === id);

describe("reduce: stream messages", () => {
  it.each<[string, StreamMessage, (s: AppState) => void]>([
    ...["agent.closed", "agent.status"].map((kind): [string, StreamMessage, (s: AppState) => void] => [
      `${kind} removes past workers before the next snapshot`,
      event(kind, { agent_id: "w1", payload: { status: "rewound" } }),
      (s) => {
        expect(agentOf(s, "w1")).toBeUndefined();
        const later = reduce(s, { type: "snapshot", workspaces: [root], inbox: [question, waiting] });
        expect(later.inbox).toEqual([question]);
        const resumed = reduce(later, { type: "snapshot", workspaces: [root, worker], inbox: [waiting] });
        expect(agentOf(resumed, "w1")).toBeTruthy();
        expect(resumed.inbox).toEqual([waiting]);
      },
    ]),
    [
      "agent.status patches the agent and invalidates its inbox cards",
      event("agent.status", { agent_id: "w1", payload: { status: "waiting" } }),
      (s) => {
        expect(agentOf(s, "w1")).toMatchObject({ status: "waiting", status_since: 200 });
        expect(s.stale).toBe(true);
      },
    ],
    [
      "agent.status of a permission still being decided doesn't ask for the person, before or after it is the person's",
      event("agent.status", { agent_id: "w1", payload: { status: "waiting", deciding: true } }),
      (s) => {
        const needs = (state: AppState) => cliStatus(agentOf(state, "w1")!, worker).needs;
        expect(needs(s)).toBe(false);
        expect(needs(reduce(s, { type: "stream", message: event("agent.status", { id: 8, agent_id: "w1", payload: { status: "waiting" } }) }))).toBe(true);
      },
    ],
    [
      // A session just started is announced only so (#216): left out, it would read as not running.
      "agent.status of an agent the snapshot lacks marks the store stale",
      event("agent.status", { agent_id: "new1", payload: { status: "processing" } }),
      (s) => expect(s.stale).toBe(true),
    ],
    [
      // A new session's pane shows from its launch's event, not a whole snapshot rendered after it.
      "agent.pane_registered puts the pane on its agent; a read begun before the event keeps it",
      event("agent.pane_registered", { agent_id: "w1", payload: { window: "%9", tmux_server: "other" } }),
      (s) => {
        expect(agentOf(s, "w1")).toMatchObject({ window: "%9", tmux_server: "other" });
        expect(s.stale).toBe(true);
        const older = reduce(s, { type: "snapshot", workspaces: [root, worker], since: 6 });
        expect(agentOf(older, "w1")).toMatchObject({ window: "%9", tmux_server: "other" });
        const newer = reduce(older, { type: "snapshot", workspaces: [root, worker], since: 7 });
        expect(agentOf(newer, "w1")).toMatchObject({ window: agentOf(loaded, "w1")?.window, tmux_server: "brindle" });
      },
    ],
    [
      "workspace.removed drops the workspace and its inbox items",
      event("workspace.removed", { workspace_id: "proj/feat-ls" }),
      (s) => {
        expect(s.workspaces.map((ws) => ws.id)).toEqual(["proj"]);
        expect(s.inbox).toEqual([question]);
      },
    ],
    [
      "an event it can't patch marks the store stale",
      event("agent.reported", { agent_id: "w1" }),
      (s) => expect(s.stale).toBe(true),
    ],
    ["resnapshot marks the store stale", { type: "resnapshot", reason: "events_lost" }, (s) => expect(s.stale).toBe(true)],
    [
      "a first liveness replaces the map",
      { type: "liveness", agents: { w1: false } },
      (s) => expect(s.alive).toEqual({ w1: false }),
    ],
    [
      "a later liveness merges changes and forgets the gone",
      { type: "liveness", agents: { w2: true }, gone: ["sup1"] },
      (s) => expect(s.alive).toEqual({ w1: true, w2: true }),
    ],
    [
      "git updates the workspace's counts",
      {
        type: "git",
        workspace_id: "proj/feat-ls",
        status: { branch: "feat/ls", base: "main", ahead: 3, behind: 1, dirty_files: ["a", "b"], unpushed: null },
      },
      (s) => expect(s.workspaces[1]).toMatchObject({ ahead: 3, behind: 1, dirty: 2 }),
    ],
    [
      "status sets the org bar and notices",
      { type: "status", bar: ["acme", "Pro"], notices: [{ id: "n1", text: "maintenance" }] },
      (s) => expect(s.org).toEqual({ bar: ["acme", "Pro"], notices: [{ id: "n1", text: "maintenance" }] }),
    ],
  ])("%s", (_case, message, check) => {
    check(reduce(loaded, { type: "stream", message }));
  });

  it("tracks the newest event id and keeps only the recent events", () => {
    let s = loaded;
    for (let id = 1; id <= RECENT_EVENTS + 5; id++) s = reduce(s, { type: "stream", message: event("agent.result", { id }) });
    s = reduce(s, { type: "stream", message: event("agent.result", { id: 3 }) }); // a replayed duplicate
    expect(s.lastEventId).toBe(RECENT_EVENTS + 5);
    expect(s.recent).toHaveLength(RECENT_EVENTS);
  });

});

describe("createAppStore", () => {
  it.each([{ subject: "other" }, { org_id: "other" }, { signed_in: false }])("invalidates chat once on a confirmed account switch %o", (change) => {
    const store = createAppStore();
    const account = { signed_in: true, subject: "me", org_id: "team" };
    store.dispatch({ type: "account", account, began: 2 });
    store.dispatch({ type: "chat_state", state: { on: true, org: "team", me: { sub: "me" }, conversations: [{ conv: "c" }] } });
    store.dispatch({ type: "chat_open", conv: "c", root: 1 });
    const before = store.getState().chat;
    const chatItem = { ...waiting, chat: { key: "chat:c:1", org: "team", conv: "c", seq: 1 } };
    store.dispatch({ type: "snapshot", workspaces: [], inbox: [question, chatItem],
      chatOwner: { org: "team", sub: "me", gen: before.gen } });
    const switched = { ...account, ...change };
    store.dispatch({ type: "account", account: switched, began: 1 });
    store.dispatch({ type: "account", account: { signed_in: true }, began: 3 });
    expect(store.getState().chat).toBe(before);
    expect(store.getState().inbox).toEqual([question, chatItem]);
    expect(store.getState().chatInboxSynced).toBe(true);
    store.dispatch({ type: "account", account: switched, began: 4 });
    expect(store.getState().inbox).toEqual([question]);
    expect(store.getState().chatInboxSynced).toBe(false);
    const cleared = store.getState().chat;
    expect(cleared.gen).toBeGreaterThan(before.gen);
    expect(cleared.reread).toBeGreaterThan(before.reread);
    expect(cleared.org).toBeNull();
    expect(cleared.threads).toEqual({});
    store.dispatch({ type: "account", account: switched, began: 5 });
    expect(store.getState().chat).toBe(cleared);
  });

  it("notifies subscribers on a change and stops after unsubscribe", () => {
    const store = createAppStore();
    let calls = 0;
    const off = store.subscribe(() => calls++);
    store.dispatch({ type: "connection", state: "open" });
    off();
    store.dispatch({ type: "connection", state: "closed" });
    expect(calls).toBe(1);
    expect(store.getState().connection).toBe("closed");
  });

  it("keeps a newer app-update announcement when the older initial status answers late", async () => {
    const idle: AppUpdateStatus = { version: "0.6.0", automatic: true, pending: null, available: null, later: false, updated: null, last_checked: null, checking: false };
    const noop = () => {};
    let announce: (s: AppUpdateStatus) => void = noop;
    let answer: (s: AppUpdateStatus) => void = noop;
    const updates = {
      status: () => new Promise<AppUpdateStatus>((resolve) => (answer = resolve)),
      watch: (on: (s: AppUpdateStatus) => void) => {
        announce = on;
        return Promise.resolve(() => {});
      },
    } as unknown as AppUpdates;
    const store = createAppStore();
    watchAppUpdates(store, updates);
    // The watch is set up and the initial status asked for (still unanswered).
    await vi.waitFor(() => expect(answer).not.toBe(noop));
    announce({ ...idle, pending: "0.7.0" });
    answer(idle);
    await Promise.resolve();
    await Promise.resolve();
    expect(store.getState().appUpdate?.pending).toBe("0.7.0");
    expect(waitingCount(store.getState())).toBe(1);
    // A notice the Inbox files under Done today is not waiting: it stays out of the count.
    store.dispatch({ type: "snapshot", workspaces: [], inbox: [{ ...waiting, kind: "pr_opened", item_key: "pr:notice:1" }] });
    expect(waitingCount(store.getState())).toBe(1);
  });
});
