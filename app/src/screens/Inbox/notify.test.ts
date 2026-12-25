import { beforeEach, expect, it, vi } from "vitest";
import type { InboxItemDTO } from "../../api/schema";
import type { ChatStateDTO } from "../../store/chat";
import { teamNews, waitingCount } from "../../store/appUpdates";
import { createAppStore } from "../../store/store";
import { READY_TITLE, tauriSink, watchInbox } from "./notify";

beforeEach(() => localStorage.clear());

it("keeps an outstanding approval quiet when the feed gains one", () => {
  const store = createAppStore();
  const notify = vi.fn();
  const stop = watchInbox(store, { notify, count: () => {} });
  try {
    store.dispatch({ type: "snapshot", workspaces: [], inbox: [] });
    store.dispatch({ type: "snapshot", workspaces: [], inbox: [{
      kind: "waiting_approval", reason: "Approval requested", inbox_group: "from_team", doc: "audit", read: false,
      waiting_approval: { plan: "audit", version: 1, waiting_on: [{ sub: "ana" }], approved_by: [] },
    }] });

    expect(waitingCount(store.getState())).toBe(0);
    expect(teamNews(store.getState())).toBe(false);
    expect(notify).not.toHaveBeenCalled();
  } finally {
    stop();
  }
});

function deletedMessage(root: number) {
  return { type: "stream", message: { type: "event", id: 1, ts: 1000, kind: "inbox.changed",
    repo_root: null, root_id: null, agent_id: null, workspace_id: null, task_id: null,
    payload: { deleted_message: { org: "o_acme", sub: "u_me", conv: "c_general", root, seq: 4 } } } } as const;
}

it.each(["account switches during permission", "membership changes before toast fallback", "message deleted during permission"])("drops a chat notification when %s", async (scenario) => {
  const store = createAppStore();
  const state = { on: true, org: "o_acme", me: { sub: "u_me", notify: "all" as const }, conversations: [{ conv: "c_general" }] };
  store.dispatch({ type: "chat_state", state });
  const fallback = scenario === "membership changes before toast fallback";
  let release!: () => void;
  const pending = new Promise<void>((resolve) => { release = resolve; });
  const sent: string[] = [];
  let toasts = 0;
  const sink = tauriSink({
    isPermissionGranted: async () => fallback,
    requestPermission: async () => { await pending; return "granted"; },
    sendNotification: ({ body }) => sent.push(body),
    registerActionTypes: async () => {},
    onAction: async () => {},
  }, undefined, fallback ? async () => {
    if (++toasts > 1) return; // The restored row can raise its own native toast after rejoining.
    await pending;
    throw new Error("toast failed");
  } : null);
  const stop = watchInbox(store, { notify: sink.notify, count: () => {} });
  const snapshot = (...inbox: InboxItemDTO[]) => store.dispatch({ type: "snapshot", workspaces: [], inbox });
  const mention: InboxItemDTO = { kind: "chat_mention", reason: "private", item_key: "chat:c_general:4",
    chat: { key: "chat:c_general:4", org: state.org, conv: "c_general", seq: 4 } };
  vi.useFakeTimers();
  try {
    snapshot();
    snapshot(mention);
    await vi.advanceTimersByTimeAsync(0);
    if (fallback) expect(toasts).toBe(1);
    if (scenario === "message deleted during permission") {
      // A grouped row can already point at identical text in a different thread.
      snapshot({ ...mention, chat: { ...mention.chat!, root: 7 } });
      store.dispatch(deletedMessage(0));
    } else {
      store.dispatch({ type: "chat_state", state: fallback ? { ...state, conversations: [] } : { ...state, me: { ...state.me, sub: "u_other" } } });
      store.dispatch({ type: "chat_state", state });
      snapshot({ ...mention });
    }
    release();
    await vi.advanceTimersByTimeAsync(0);
    expect(sent).toEqual([]);
  } finally {
    stop();
    vi.useRealTimers();
  }
});

it.each<InboxItemDTO>([
  { kind: "visual", visual_kind: "plan", visual_id: "v_plan", reason: "plan is ready" },
  { kind: "plan_offer", reason: "Plan first?" },
])("announces a replacement $kind even when the previous card was never absent", (item) => {
  const store = createAppStore();
  const notify = vi.fn();
  const count = vi.fn();
  const stop = watchInbox(store, { notify, count });
  const snapshot = (...inbox: InboxItemDTO[]) => store.dispatch({ type: "snapshot", workspaces: [], inbox });
  const original = { ...item, agent_id: "sup1", workspace_id: "proj", request_id: "first" };
  snapshot(original);
  snapshot({ ...original, request_id: "next" });
  expect(notify).toHaveBeenCalledTimes(1);
  expect(count).toHaveBeenLastCalledWith(1);
  snapshot();
  expect(count).toHaveBeenLastCalledWith(0);
  stop();
});

it("announces only a PR's opening and its new failure through CI, dismissal, and a push", () => {
  let store = createAppStore();
  const notify = vi.fn();
  const sink = { notify, count: () => {} };
  const snapshot = (...inbox: InboxItemDTO[]) => store.dispatch({ type: "snapshot", workspaces: [], inbox });
  const opened: InboxItemDTO = {
    kind: "pr_opened", reason: "PR opened", detail: "#587 Ship the change", url: "https://github.com/o/r/pull/587",
    agent_id: "sup1", root_id: "sup1", workspace_id: "proj",
  };
  const failed: InboxItemDTO = {
    ...opened, kind: "pr_failed", reason: "PR needs attention", detail: "The PR's CI checks failed.",
    checks_state: "failed", pr_head_sha: "abc",
  };
  const stop = watchInbox(store, sink);
  snapshot();
  snapshot(opened);
  expect(notify).toHaveBeenCalledTimes(1);
  snapshot({ ...opened, checks_state: "running" });
  snapshot({ ...opened, checks_state: "failed" }); // A worker is still busy.
  expect(notify).toHaveBeenCalledTimes(1);
  snapshot(failed); // Idle, so the failure surfaces.
  expect(notify).toHaveBeenCalledTimes(2);
  snapshot(); // The person dismisses the failure card.
  snapshot({ ...opened, checks_state: "failed" }); // A worker picks it up again.
  expect(notify).toHaveBeenCalledTimes(2);

  snapshot(); // The push is visible locally before the PR lookup catches up.
  stop();
  store = createAppStore();
  const stopRelaunched = watchInbox(store, sink);
  snapshot();
  snapshot({ ...opened, checks_state: "running" });
  snapshot({ ...opened, checks_state: "passed" });
  expect(notify).toHaveBeenCalledTimes(2);
  stopRelaunched();
});

it("announces a new failure after passing and ignores changes within a failed run", () => {
  const store = createAppStore();
  const notify = vi.fn();
  const opened: InboxItemDTO = { kind: "pr_opened", reason: "PR opened", agent_id: "sup1", workspace_id: "proj", url: "https://github.com/o/r/pull/408" };
  const snapshot = (...inbox: InboxItemDTO[]) => store.dispatch({ type: "snapshot", workspaces: [], inbox });
  const stop = watchInbox(store, { notify, count: () => {} });

  snapshot(opened);
  expect(notify).toHaveBeenCalledTimes(0);
  // A push temporarily removes even a PR present at initial sync.
  snapshot();
  snapshot({ ...opened });
  expect(notify).toHaveBeenCalledTimes(0);

  // The same session can open another PR without an intervening empty poll.
  const next = { ...opened, url: "https://github.com/o/r/pull/409" };
  snapshot(next);
  expect(notify).toHaveBeenCalledTimes(1);
  snapshot();
  snapshot({ ...next });
  expect(notify).toHaveBeenCalledTimes(1);

  const failed = { ...next, kind: "pr_failed", detail: "test failed" };
  snapshot(failed);
  expect(notify).toHaveBeenCalledTimes(2);
  snapshot(next);
  snapshot();
  snapshot({ ...failed });
  snapshot(next);
  expect(notify).toHaveBeenCalledTimes(2);
  snapshot({ ...failed, detail: "lint failed", pr_head_sha: "def" });
  expect(notify).toHaveBeenCalledTimes(2);
  snapshot({ ...next, checks_state: "passed" });
  snapshot(failed);
  expect(notify).toHaveBeenCalledTimes(3);
  stop();
});

it("remembers an open PR after hundreds of later openings and a relaunch", () => {
  let store = createAppStore();
  const notify = vi.fn();
  const sink = { notify, count: () => {} };
  const snapshot = (...inbox: InboxItemDTO[]) => store.dispatch({ type: "snapshot", workspaces: [], inbox });
  const opened: InboxItemDTO = { kind: "pr_opened", reason: "PR opened", url: "https://github.com/o/r/pull/1" };
  const later = Array.from({ length: 501 }, (_, index) => ({ ...opened, url: `https://github.com/o/r/pull/${index + 2}` }));
  const stop = watchInbox(store, sink);
  snapshot();
  snapshot(opened);
  snapshot(opened, ...later);
  expect(notify).toHaveBeenCalledTimes(later.length + 1);

  const running: InboxItemDTO = { ...opened, checks_state: "running" };
  snapshot(running, ...later);
  expect(notify).toHaveBeenCalledTimes(later.length + 1);
  stop();

  store = createAppStore();
  const stopRelaunched = watchInbox(store, sink);
  snapshot(...later); // The first PR's card is temporarily absent on launch.
  snapshot(running, ...later);
  expect(notify).toHaveBeenCalledTimes(later.length + 1);
  stopRelaunched();
});

it.each([false, true])("remembers a PR failure hidden at launch (legacy history: %s)", (legacy) => {
  const failed = {
    kind: "pr_failed", reason: "PR needs attention", url: "https://github.com/o/r/pull/549",
    detail: "conflicts", pr_head_sha: "abc",
  };
  const source = JSON.stringify(["sup1", "feat/branch", failed.url]);
  const current = { ...failed, request_id: `${source}:1` };
  const recovered = { ...failed, url: "https://github.com/o/r/pull/550" };
  const notify = vi.fn();
  const launch = () => {
    const store = createAppStore();
    return {
      stop: watchInbox(store, { notify, count: () => {} }),
      snapshot: (...inbox: InboxItemDTO[]) => store.dispatch({ type: "snapshot", workspaces: [], inbox }),
    };
  };
  const first = launch();
  first.snapshot();
  first.snapshot(legacy ? failed : current);
  expect(notify).toHaveBeenCalledTimes(1);
  first.stop();

  if (legacy) {
    // An installed older desktop wrote the URL, HEAD and detail tuple.
    localStorage.setItem("brindle.inbox.pr-failure-history",
      JSON.stringify([failed, recovered].map(({ url, pr_head_sha, detail }) => JSON.stringify([url, pr_head_sha, detail]))));
  }
  const relaunched = launch();
  relaunched.snapshot();
  relaunched.snapshot({ ...current, pr_head_sha: "def", detail: "new log" });
  expect(notify).toHaveBeenCalledTimes(1);
  relaunched.snapshot({ ...current, kind: "pr_opened", checks_state: "failed" });
  expect(notify).toHaveBeenCalledTimes(1);
  relaunched.snapshot(current);
  expect(notify).toHaveBeenCalledTimes(1);
  // The daemon observed passing even though the dismissed opening was absent.
  relaunched.snapshot({ ...current, request_id: `${source}:2` });
  expect(notify).toHaveBeenCalledTimes(2);
  if (legacy) {
    // A PR may recover and fail again before the new desktop ever sees its card.
    const recoveredSource = JSON.stringify(["sup2", "feat/other", recovered.url]);
    relaunched.snapshot({ ...recovered, request_id: `${recoveredSource}:2` });
    expect(notify).toHaveBeenCalledTimes(3);
  }
  relaunched.stop();
});

it("announces a prepared PR once per decision across gaps", () => {
  const store = createAppStore();
  const notify = vi.fn();
  const snapshot = (...inbox: InboxItemDTO[]) => store.dispatch({ type: "snapshot", workspaces: [], inbox });
  const stop = watchInbox(store, { notify, count: () => {} });
  const ready = { kind: "pr_ready", reason: "Ready for approval", agent_id: "sup1", request_id: "ready-1" };
  snapshot();
  snapshot(ready);
  snapshot();
  snapshot({ ...ready, detail: "Updated title" });
  expect(notify.mock.calls.map(([title]) => title)).toEqual([READY_TITLE]);
  snapshot({ ...ready, request_id: "ready-2" });
  expect(notify).toHaveBeenCalledTimes(2);
  stop();
});

it("c2 pause holds a notification and raises it when the pause ends", () => {
  vi.useFakeTimers();
  vi.setSystemTime(1_000_000);
  try {
    const store = createAppStore();
    const notify = vi.fn();
    const count = vi.fn();
    const snapshot = (...inbox: InboxItemDTO[]) => store.dispatch({ type: "snapshot", workspaces: [], inbox });
    const mention = (seq: number): InboxItemDTO => ({
      kind: "chat_mention", reason: "Mentioned you", inbox_group: "from_team", read: false, item_key: `chat:c_general:${seq}`,
      excerpt: "@david can you look?", chat: { key: `chat:c_general:${seq}`, org: "o_acme", conv: "c_general", conv_name: "general", seq },
    });
    const stop = watchInbox(store, { notify, count });
    snapshot();
    const account = { on: true, org: "o_acme" };
    store.dispatch({ type: "chat_state", state: { ...account, me: { notify: "all" } } });
    snapshot(mention(1)); // still connecting
    store.dispatch({ type: "chat_state", state: { ...account, me: { sub: "u_me" }, conversations: [{ conv: "c_general" }] } });
    snapshot(mention(2)); // preferences not loaded
    expect(notify).not.toHaveBeenCalled();
    // Paused for a minute from now.
    store.dispatch({ type: "chat_me", me: { sub: "u_me", notify: "all", pause_until: 1_000 + 60 } });
    snapshot(mention(4));
    expect(notify).not.toHaveBeenCalled();
    expect(count).toHaveBeenLastCalledWith(1);          // the Inbox number still moves while paused

    const reply = { ...mention(4), item_key: "reply", chat: { ...mention(4).chat!, key: "reply", root: 7 } };
    snapshot(mention(4), reply);
    store.dispatch(deletedMessage(7));
    expect.soft(store.getState().inbox).toEqual([mention(4)]);
    store.dispatch({ type: "snapshot", workspaces: [], inbox: [mention(4), reply], since: 0 });
    expect.soft(store.getState().inbox).toEqual([mention(4)]);

    vi.advanceTimersByTime(59_000);
    expect(notify).not.toHaveBeenCalled();
    vi.advanceTimersByTime(1_000);                       // the pause ends: what arrived is raised, once
    expect(notify).toHaveBeenCalledTimes(1);
    snapshot(mention(4), mention(5));                    // after the pause, a new one notifies at once
    expect(notify).toHaveBeenCalledTimes(2);
    stop();
  } finally {
    vi.useRealTimers();
  }
});

it.each<[string, ChatStateDTO]>([
  ["conversation removed during refresh", { on: true, org: "o_acme", me: { sub: "u_me", notify: "all", pause_until: 1_000 + 60 }, conversations: [] }],
  ["sign-out", { on: false, why_off: "signed_out" }],
  ["chat turned off", { on: false, why_off: "disabled", org: "o_acme" }],
  // Another person, paused longer: the old wake would raise the first person's excerpt when it ends.
  ["account switch", { on: true, org: "o_acme", me: { sub: "u_other", notify: "all", pause_until: 1_000 + 120 } }],
])("c2 pause drops what it held on %s before the Inbox is read again", (_, next) => {
  vi.useFakeTimers();
  vi.setSystemTime(1_000_000);
  try {
    const store = createAppStore();
    const notify = vi.fn();
    const snapshot = (...inbox: InboxItemDTO[]) => store.dispatch({ type: "snapshot", workspaces: [], inbox });
    const mention: InboxItemDTO = {
      kind: "chat_mention", reason: "Mentioned you", inbox_group: "from_team", read: false, item_key: "chat:c_general:4",
      excerpt: "@david the private plan", chat: { key: "chat:c_general:4", org: "o_acme", conv: "c_general", conv_name: "general", seq: 4 },
    };
    store.dispatch({ type: "chat_state", state: { on: true, org: "o_acme", me: { sub: "u_me", notify: "all", pause_until: 1_000 + 60 },
      conversations: [{ conv: "c_general" }] } });
    let badge = 0;
    const stop = watchInbox(store, { notify, count: (n) => { badge = n; } });
    snapshot();
    snapshot(mention);
    expect(badge).toBe(1);
    store.dispatch({ type: "chat_state", state: next });
    expect.soft(badge).toBe(0);
    vi.advanceTimersByTime(180_000);
    expect(notify).not.toHaveBeenCalled();
    stop();
  } finally {
    vi.useRealTimers();
  }
});
