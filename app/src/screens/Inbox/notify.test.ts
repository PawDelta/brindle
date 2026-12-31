import { beforeEach, expect, it, vi } from "vitest";
import type { InboxItemDTO } from "../../api/schema";
import type { ChatStateDTO } from "../../store/chat";
import { waitingCount } from "../../store/appUpdates";
import { createAppStore } from "../../store/store";
import { READY_TITLE, tauriSink, watchInbox } from "./notify";

beforeEach(() => localStorage.clear());

it("only stopped work and new visuals notify, with the question or reason for a pause or wait", () => {
  const store = createAppStore();
  const notices = new Map<string | undefined, string>();
  const told: (string | undefined)[] = [];   // every delivery, in order: a repeat for one session counts
  const stop = watchInbox(store, { notify: (_, body, _link, session) => { told.push(session); notices.set(session, body); }, count: () => {} });
  const snapshot = (...inbox: InboxItemDTO[]) => store.dispatch({ type: "snapshot", workspaces: [], inbox });
  const item = (kind: string): InboxItemDTO => ({ kind, reason: kind, root_id: kind, agent_id: kind });
  const ready = { ...item("visual"), visual_id: "v1", reason: "visual is ready" };
  snapshot();
  snapshot(ready, item("doc"), item("signed_off"), item("plan_approved"), item("unknown"),
    item("access_requested"), item("job_incident"),
    { ...item("question"), detail: "Which branch?" },
    { ...item("paused"), detail: "Budget reached" },
    { ...item("waiting"), detail: "Choose a target" });
  expect.soft([...notices.keys()]).toEqual(["visual", "access_requested", "job_incident", "question", "paused", "waiting"]);
  expect.soft(notices.get("question")).toContain("Which branch?");
  expect.soft(notices.get("paused")).toContain("Budget reached");
  expect.soft(notices.get("waiting")).toContain("Choose a target");
  notices.clear();
  snapshot({ ...ready, visual_rev: 2 });
  snapshot({ ...ready, visual_rev: 2 }, { ...item("visual"), root_id: "other", visual_id: "v2" });
  // A new revision of a visual already told is quiet; another visual is new.
  expect([...notices.keys()]).toEqual(["other"]);
  // One that now asks you to choose is told once more, and its next revision not again.
  told.length = 0;
  snapshot({ ...ready, reason: "asks you to choose", visual_rev: 3 });
  snapshot({ ...ready, reason: "asks you to choose", visual_rev: 4 });
  expect(told).toEqual(["visual"]);
  // Answered (gone from the feed), then revised with a new choice: told again. Back to ready: quiet.
  told.length = 0;
  snapshot();
  snapshot({ ...ready, reason: "asks you to choose", visual_rev: 5 });
  snapshot({ ...ready, visual_rev: 6 });
  expect(told).toEqual(["visual"]);
  // First published as a choice, answered, then revised with none: told once only.
  told.length = 0;
  const asks = { ...item("visual"), root_id: "asks", visual_id: "v4", reason: "asks you to choose" };
  snapshot(asks);
  snapshot();
  snapshot({ ...asks, reason: "visual is ready", visual_rev: 2 });
  expect(told).toEqual(["asks"]);
  // Read (gone from the feed), then revised: still quiet. A visual never seen still alerts.
  notices.clear();
  snapshot();
  snapshot({ ...ready, visual_rev: 7 }, { ...item("visual"), root_id: "third", visual_id: "v3" });
  expect([...notices.keys()]).toEqual(["third"]);
  // A doc to review counts toward the Inbox total.
  snapshot();
  snapshot(ready);
  expect(waitingCount(store.getState())).toBe(1);
  // Read, the app restarted, then revised: still quiet (what was told outlives the launch).
  stop();
  snapshot();
  const after: (string | undefined)[] = [];
  const again = watchInbox(store, { notify: (_, _body, _link, session) => { after.push(session); }, count: () => {} });
  snapshot();
  snapshot({ ...ready, visual_rev: 9 });
  expect(after).toEqual([]);
  again();
});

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

/* A live `chat.changed` for a message sent with @here, `at` seconds from now. */
function heardHere(id: number, payload: { seq: number; root?: number; reply?: number }, at = 1) {
  return { type: "stream", message: { type: "event", id, ts: 1000, kind: "chat.changed", repo_root: null, root_id: null,
    agent_id: null, workspace_id: null, task_id: null,
    payload: { org: "o_acme", what: "here", conv: "c_general", at: Math.floor(Date.now() / 1000) + at, ...payload } } } as const;
}

const signedIn = (me: object = {}, conv: object = {}): ChatStateDTO => ({ on: true, org: "o_acme",
  me: { sub: "u_me", notify: "mentions", ...me }, conversations: [{ conv: "c_general", name: "general", ...conv }] });

it.each(["missed", "live"])("keeps %s messages across a quit during a pause", async (source) => {
  vi.useFakeTimers();
  const notify = vi.fn();
  const sink = tauriSink({ isPermissionGranted: async () => true, requestPermission: async () => "granted",
    sendNotification: notify, registerActionTypes: async () => {}, onAction: async () => {} }, undefined, null);
  const message: InboxItemDTO = { kind: "chat_mention", reason: "", created_at: 150, read: false,
    item_key: "chat:c_general:4", chat: { key: "chat:c_general:4", org: "o_acme", conv: "c_general", seq: 4 } };
  const launch = (at: number, inbox: InboxItemDTO[], pause = 0) => {
    vi.setSystemTime(at * 1000);
    const store = createAppStore();
    const stop = watchInbox(store, { notify: sink.notify, count: () => {} });
    store.dispatch({ type: "chat_state", state: signedIn({ pause_until: pause }) });
    store.dispatch({ type: "snapshot", workspaces: [], inbox });
    return { stop, store };
  };
  try {
    launch(100, []).stop();
    const paused = launch(200, source === "missed" ? [message] : [], 300);
    if (source === "live") {
      vi.setSystemTime(210_000);
      paused.store.dispatch({ type: "snapshot", workspaces: [], inbox: [{ ...message, created_at: 205 }] });
    }
    paused.stop();
    expect(notify).not.toHaveBeenCalled();
    const row = source === "live" ? { ...message, created_at: 205 } : message;
    const { stop } = launch(400, [row]);
    await vi.advanceTimersByTimeAsync(0);
    expect(notify).toHaveBeenCalledTimes(1);
    stop();
    launch(500, [row]).stop();
    expect(notify).toHaveBeenCalledTimes(1);
  } finally { vi.useRealTimers(); }
});

it("delivers the remaining missed row when another is read during permission", async () => {
  vi.useFakeTimers();
  vi.setSystemTime(100_000);
  const first = createAppStore();
  const stopFirst = watchInbox(first, { notify: () => {}, count: () => {} });
  first.dispatch({ type: "chat_state", state: signedIn() });
  first.dispatch({ type: "snapshot", workspaces: [], inbox: [] });
  stopFirst();
  vi.setSystemTime(200_000);
  let release!: () => void;
  const pending = new Promise<void>((resolve) => { release = resolve; });
  const sent = vi.fn();
  const sink = tauriSink({ isPermissionGranted: async () => { await pending; return true; },
    requestPermission: async () => "granted", sendNotification: sent,
    registerActionTypes: async () => {}, onAction: async () => {} }, undefined, null);
  const store = createAppStore();
  const stop = watchInbox(store, { notify: sink.notify, count: () => {} });
  const message = (seq: number): InboxItemDTO => ({ kind: "chat_mention", reason: "", created_at: 150, read: false,
    item_key: `chat:c_general:${seq}`, chat: { key: `chat:c_general:${seq}`, org: "o_acme", conv: "c_general", seq } });
  try {
    store.dispatch({ type: "chat_state", state: signedIn() });
    store.dispatch({ type: "snapshot", workspaces: [], inbox: [message(4), message(5)] });
    store.dispatch({ type: "snapshot", workspaces: [], inbox: [{ ...message(4), read: true }, message(5)] });
    release();
    await vi.advanceTimersByTimeAsync(0);
    expect(sent).toHaveBeenCalledTimes(1);
    expect(sent.mock.calls[0][0].extra.url).toContain("seq=5");
  } finally { stop(); vi.useRealTimers(); }
});

it("does not repeat a live message arriving while a missed notice awaits permission", async () => {
  vi.useFakeTimers();
  vi.setSystemTime(100_000);
  const first = createAppStore();
  const stopFirst = watchInbox(first, { notify: () => {}, count: () => {} });
  first.dispatch({ type: "chat_state", state: signedIn() });
  first.dispatch({ type: "snapshot", workspaces: [], inbox: [] });
  stopFirst();
  let release!: () => void;
  const pending = new Promise<void>((resolve) => { release = resolve; });
  const sent = vi.fn();
  const sink = tauriSink({ isPermissionGranted: async () => { await pending; return true; },
    requestPermission: async () => "granted", sendNotification: sent,
    registerActionTypes: async () => {}, onAction: async () => {} }, undefined, null);
  const message = (seq: number, created_at: number): InboxItemDTO => ({ kind: "chat_mention", reason: "", created_at, read: false,
    item_key: `chat:c_general:${seq}`, chat: { key: `chat:c_general:${seq}`, org: "o_acme", conv: "c_general", seq } });
  const rows = [message(4, 150), message(5, 250)];
  vi.setSystemTime(200_000);
  const store = createAppStore();
  const stop = watchInbox(store, { notify: sink.notify, count: () => {} });
  try {
    store.dispatch({ type: "chat_state", state: signedIn() });
    store.dispatch({ type: "snapshot", workspaces: [], inbox: [rows[0]] });
    vi.setSystemTime(300_000);
    store.dispatch({ type: "snapshot", workspaces: [], inbox: rows });
    release();
    await vi.advanceTimersByTimeAsync(0);
    expect(sent).toHaveBeenCalledTimes(2);
    stop();
    vi.setSystemTime(400_000);
    const reopened = createAppStore();
    const stopReopened = watchInbox(reopened, { notify: sink.notify, count: () => {} });
    reopened.dispatch({ type: "chat_state", state: signedIn() });
    reopened.dispatch({ type: "snapshot", workspaces: [], inbox: rows });
    await vi.advanceTimersByTimeAsync(0);
    expect(sent).toHaveBeenCalledTimes(2);
    stopReopened();
  } finally { stop(); vi.useRealTimers(); }
});

it("keeps held live messages when the app quits while their delivery is pending", async () => {
  vi.useFakeTimers();
  vi.setSystemTime(100_000);
  let release!: () => void;
  const pending = new Promise<void>((resolve) => { release = resolve; });
  const sent = vi.fn();
  const api = { isPermissionGranted: async () => { await pending; return true; }, requestPermission: async () => "granted",
    sendNotification: sent, registerActionTypes: async () => {}, onAction: async () => {} };
  const store = createAppStore();
  const stop = watchInbox(store, { notify: tauriSink(api, undefined, null).notify, count: () => {} });
  const row: InboxItemDTO = { kind: "chat_mention", reason: "", created_at: 150, read: false,
    item_key: "chat:c_general:4", chat: { key: "chat:c_general:4", org: "o_acme", conv: "c_general", seq: 4 } };
  const rows = [row, { ...row, item_key: "chat:c_general:5", chat: { ...row.chat!, key: "chat:c_general:5", seq: 5 } }];
  try {
    store.dispatch({ type: "chat_state", state: signedIn({ pause_until: 200 }) });
    store.dispatch({ type: "snapshot", workspaces: [], inbox: [] });
    vi.setSystemTime(160_000);
    store.dispatch({ type: "snapshot", workspaces: [], inbox: rows });
    await vi.advanceTimersByTimeAsync(40_000);
    stop();
    release();
    await vi.advanceTimersByTimeAsync(0);
    expect(sent).not.toHaveBeenCalled();
    vi.setSystemTime(300_000);
    const reopened = createAppStore();
    const stopReopened = watchInbox(reopened, { notify: tauriSink(api, undefined, null).notify, count: () => {} });
    reopened.dispatch({ type: "chat_state", state: signedIn() });
    reopened.dispatch({ type: "snapshot", workspaces: [], inbox: rows });
    await vi.advanceTimersByTimeAsync(0);
    expect(sent).toHaveBeenCalledTimes(1);
    stopReopened();
  } finally { stop(); vi.useRealTimers(); }
});

it.each(["denied", "error"])("releases the queue after a permission %s", async (outcome) => {
  vi.useFakeTimers();
  vi.setSystemTime(100_000);
  const initial = createAppStore();
  const stopInitial = watchInbox(initial, { notify: () => {}, count: () => {} });
  initial.dispatch({ type: "chat_state", state: signedIn() });
  initial.dispatch({ type: "snapshot", workspaces: [], inbox: [] });
  stopInitial();
  let permitted = false;
  const sent = vi.fn();
  const sink = tauriSink({ isPermissionGranted: async () => {
    if (!permitted && outcome === "error") throw new Error("permission unavailable");
    return permitted;
  }, requestPermission: async () => permitted ? "granted" : "denied",
    sendNotification: sent, registerActionTypes: async () => {}, onAction: async () => {} }, undefined, null);
  const message = (seq: number, created_at: number): InboxItemDTO => ({ kind: "chat_mention", reason: "", created_at, read: false,
    item_key: `chat:c_general:${seq}`, chat: { key: `chat:c_general:${seq}`, org: "o_acme", conv: "c_general", seq } });
  const rows = [message(4, 150), message(5, 250)];
  vi.setSystemTime(200_000);
  const store = createAppStore();
  const stop = watchInbox(store, { notify: sink.notify, count: () => {} });
  try {
    store.dispatch({ type: "chat_state", state: signedIn() });
    store.dispatch({ type: "snapshot", workspaces: [], inbox: [rows[0]] });
    await vi.advanceTimersByTimeAsync(0);
    expect(sent).not.toHaveBeenCalled();
    permitted = true;
    vi.setSystemTime(300_000);
    store.dispatch({ type: "snapshot", workspaces: [], inbox: rows });
    await vi.advanceTimersByTimeAsync(0);
    expect(sent).toHaveBeenCalledTimes(1);
    stop();
    vi.setSystemTime(400_000);
    const reopened = createAppStore();
    const stopReopened = watchInbox(reopened, { notify: sink.notify, count: () => {} });
    reopened.dispatch({ type: "chat_state", state: signedIn() });
    reopened.dispatch({ type: "snapshot", workspaces: [], inbox: rows });
    await vi.advanceTimersByTimeAsync(0);
    expect(sent).toHaveBeenCalledTimes(outcome === "error" ? 2 : 1);
    stopReopened();
  } finally { stop(); vi.useRealTimers(); }
});

it("chat_reliability announces missed mentions and DMs once on the first owned read", async () => {
  vi.useFakeTimers();
  try {
    const links: unknown[] = [];
    const opened: string[] = [];
    let tap!: (url: unknown) => void;
    const { notify } = tauriSink({
      isPermissionGranted: async () => true,
      requestPermission: async () => "granted",
      sendNotification: ({ extra }) => links.push(extra?.url),
      registerActionTypes: async () => {},
      onAction: async (cb) => { tap = (url) => cb({ actionId: "tap", notification: { extra: { url } } }); },
    }, async () => {}, null, (link) => opened.push(link), () => {});
    const launch = async (at: number, inbox: InboxItemDTO[], me = {}) => {
      vi.setSystemTime(at * 1000);
      const store = createAppStore();
      const stop = watchInbox(store, { notify, count: () => {} });
      store.dispatch({ type: "snapshot", workspaces: [], inbox: [], chatOwner: null });
      store.dispatch({ type: "chat_state", state: { ...signedIn(me), conversations: [
        { conv: "c_general" }, { conv: "c_dm", type: "dm" }, { conv: "quiet", muted: true },
      ] } });
      store.dispatch({ type: "snapshot", workspaces: [], inbox });
      store.dispatch({ type: "snapshot", workspaces: [], inbox: [...inbox] });
      await vi.advanceTimersByTimeAsync(0);
      stop();
    };
    const message = (seq: number, conv = "c_general"): InboxItemDTO => ({
      kind: conv === "c_dm" ? "chat_direct" : "chat_mention", reason: "", created_at: seq, read: false,
      item_key: `chat:${conv}:${seq}`, chat: { key: `chat:${conv}:${seq}`, org: "o_acme", conv, seq },
    });
    await launch(100, [message(90)]);
    expect(links).toHaveLength(0);
    await launch(200, [message(100), message(110, "quiet"), { ...message(120), read: true },
      { ...message(130), kind: "chat_thread_reply" }, message(150)]);
    expect(links).toEqual(["brindle://chat/o_acme/c_general?seq=150"]);
    const missed = [message(150), message(210), message(220, "c_dm")];
    await launch(300, missed);
    expect(links).toHaveLength(2);
    tap(links[1]);
    expect(opened).toEqual(["brindle://inbox"]);
    await launch(400, missed);
    await launch(500, [message(450)], { notify: "nothing" });
    expect(links).toHaveLength(2);
    await launch(600, [message(550, "c_dm")]);
    expect(links[2]).toBe("brindle://chat/o_acme/c_dm?seq=550");
  } finally {
    vi.useRealTimers();
  }
});

const READER = {
  chatMessages: async () => ({ messages: [{ seq: 4, text: "@here ship it", by: { kind: "person", sub: "u_maya" } }] }),
  chatThread: async () => ({ messages: [{ seq: 2, root: 7, text: "@here in here", by: { kind: "person", sub: "u_maya" } }] }),
  chatPeople: async () => ({ people: [{ sub: "u_maya", handle: "maya" }] }),
};

it("a live @here notifies once, its Inbox row not again, and a click opens the message or the reply", async () => {
  const store = createAppStore();
  store.dispatch({ type: "chat_state", state: signedIn() });
  const sent: { body: string; url: unknown }[] = [];
  const opened: string[] = [];
  let tap!: (url: unknown) => void;
  const sink = tauriSink({
    isPermissionGranted: async () => true,
    requestPermission: async () => "granted",
    sendNotification: ({ body, extra }) => sent.push({ body, url: extra?.url }),
    registerActionTypes: async () => {},
    onAction: async (cb) => { tap = (url) => cb({ actionId: "tap", notification: { extra: { url } } }); },
  }, async () => { throw new Error("not a web page"); }, null, (link) => opened.push(link), () => opened.push("window forward"));
  const stop = watchInbox(store, { notify: sink.notify, count: () => {} }, READER);
  const snapshot = (...inbox: InboxItemDTO[]) => store.dispatch({ type: "snapshot", workspaces: [], inbox });
  snapshot();
  store.dispatch(heardHere(1, { seq: 4 }));
  store.dispatch(heardHere(2, { seq: 4 }));
  await vi.waitFor(() => expect(sent).toHaveLength(1));
  // The same message's mention row, arriving after.
  snapshot({ kind: "chat_mention", reason: "Mentioned you", inbox_group: "from_team", read: false, item_key: "chat:c_general:4",
    chat: { key: "chat:c_general:4", org: "o_acme", conv: "c_general", seq: 4 } });
  store.dispatch(heardHere(3, { seq: 9, root: 7, reply: 2 }));
  await vi.waitFor(() => expect(sent).toHaveLength(2));
  expect(sent.map((s) => s.url)).toEqual(["brindle://chat/o_acme/c_general?seq=4", "brindle://chat/o_acme/c_general?seq=2&root=7"]);
  expect(sent[0].body).toContain("@maya");
  tap(sent[1].url);
  expect(opened).toEqual(["window forward", sent[1].url]);
  stop();
});

it("an @here whose message can't be read still notifies, once", async () => {
  const store = createAppStore();
  store.dispatch({ type: "chat_state", state: signedIn() });
  const notify = vi.fn();
  const fail = async () => { throw new Error("unreachable"); };
  const stop = watchInbox(store, { notify, count: () => {} }, { chatMessages: fail, chatThread: fail, chatPeople: fail });
  const snapshot = (...inbox: InboxItemDTO[]) => store.dispatch({ type: "snapshot", workspaces: [], inbox });
  snapshot();
  store.dispatch(heardHere(1, { seq: 4 }));
  await vi.waitFor(() => expect(notify).toHaveBeenCalledTimes(1));
  snapshot({ kind: "chat_mention", reason: "Mentioned you", inbox_group: "from_team", read: false, item_key: "chat:c_general:4",
    chat: { key: "chat:c_general:4", org: "o_acme", conv: "c_general", seq: 4 } });
  expect(notify).toHaveBeenCalledTimes(1);
  expect(notify.mock.calls[0][2]).toBe("brindle://chat/o_acme/c_general?seq=4");
  stop();
});

it("a thread mention's notification opens the reply itself, and reading in chat clears the icon count", () => {
  const store = createAppStore();
  store.dispatch({ type: "chat_state", state: { ...signedIn(), conversations: [
    { conv: "c_general", name: "general", head: 10, read_seq: 3 },
    { conv: "c_dm", type: "dm", head: 4, read_seq: 3 },
  ] } });
  const notify = vi.fn();
  const count = vi.fn();
  const stop = watchInbox(store, { notify, count });
  const snapshot = (...inbox: InboxItemDTO[]) => store.dispatch({ type: "snapshot", workspaces: [], inbox });
  const threadMention: InboxItemDTO = {
    kind: "chat_mention", reason: "Mentioned you", inbox_group: "from_team", read: false, item_key: "chat:c_general:9",
    chat: { key: "chat:c_general:9", org: "o_acme", conv: "c_general", seq: 9, root: 7, thread_seq: 3 },
  };
  const threadMentionNoSeq: InboxItemDTO = {
    kind: "chat_mention", reason: "Mentioned you", inbox_group: "from_team", read: false, item_key: "chat:c_general:10",
    chat: { key: "chat:c_general:10", org: "o_acme", conv: "c_general", seq: 10, root: 7 },
  };
  const channelMention: InboxItemDTO = {
    kind: "chat_mention", reason: "Mentioned you", inbox_group: "from_team", read: false, item_key: "chat:c_general:5",
    chat: { key: "chat:c_general:5", org: "o_acme", conv: "c_general", seq: 5 },
  };
  const dm: InboxItemDTO = {
    kind: "chat_direct", reason: "Sent you a message", inbox_group: "from_team", read: false, item_key: "chat-dm:c_dm",
    chat: { key: "chat-dm:c_dm", org: "o_acme", conv: "c_dm", seq: 4 },
  };
  const dmNoSeq: InboxItemDTO = {
    kind: "chat_direct", reason: "Sent you a message", inbox_group: "from_team", read: false, item_key: "chat-dm:c_dm:plain",
    chat: { key: "chat-dm:c_dm:plain", org: "o_acme", conv: "c_dm" },
  };
  snapshot();
  snapshot(threadMention, threadMentionNoSeq, channelMention, dm, dmNoSeq);
  expect(notify.mock.calls.map(([, , link]) => link)).toEqual([
    "brindle://chat/o_acme/c_general?seq=3&root=7",
    "brindle://chat/o_acme/c_general?root=7",
    "brindle://chat/o_acme/c_general?seq=5",
    "brindle://chat/o_acme/c_dm?seq=4",
    "brindle://chat/o_acme/c_dm",
  ]);
  expect(count).toHaveBeenLastCalledWith(5);

  // Reading the channel clears the channel mention, not either thread mention.
  store.dispatch({ type: "chat_read", conv: "c_general", read_seq: 10, mentions: 0 });
  expect(count).toHaveBeenLastCalledWith(4);
  // A subsequent stale snapshot keeps the channel mention read (and retains dmNoSeq).
  snapshot(threadMention, threadMentionNoSeq, channelMention, dm, dmNoSeq);
  expect(count).toHaveBeenLastCalledWith(4);
  // A partial thread read (reply 1) clears neither reply 3 nor the legacy thread mention missing thread_seq.
  store.dispatch({ type: "chat_read", conv: "c_general", root: 7, read_seq: 1, mentions: 0 });
  expect(count).toHaveBeenLastCalledWith(4);
  // Reading reply 3 clears threadMention; the legacy row without thread_seq waits for authoritative server read state.
  store.dispatch({ type: "chat_read", conv: "c_general", root: 7, read_seq: 3, mentions: 0 });
  expect(count).toHaveBeenLastCalledWith(3);
  // Reading the old cached head (4) clears the sequenced DM (seq 4), but does NOT clear the sequence-less DM
  // (which may belong to head 5 before the conv cache catches up).
  store.dispatch({ type: "chat_read", conv: "c_dm", read_seq: 4, mentions: 0 });
  expect(count).toHaveBeenLastCalledWith(2);
  // A new unread sequence-less DM arriving while the cached DM head is already fully read still notifies and counts.
  const newerDmNoSeq: InboxItemDTO = {
    kind: "chat_direct", reason: "Sent you a message", inbox_group: "from_team", read: false,
    item_key: "chat-dm:c_dm:newer", excerpt: "are you free?",
    chat: { key: "chat-dm:c_dm:newer", org: "o_acme", conv: "c_dm", count: 2 },
  };
  const beforeNotify = notify.mock.calls.length;
  snapshot(threadMention, threadMentionNoSeq, channelMention, dm, dmNoSeq, newerDmNoSeq);
  expect(notify).toHaveBeenCalledTimes(beforeNotify + 1);
  expect(count).toHaveBeenLastCalledWith(3);
  // Authoritative server read state clears sequence-less DMs and the legacy thread mention once actually read.
  snapshot(
    threadMention,
    { ...threadMentionNoSeq, read: true },
    channelMention,
    dm,
    { ...dmNoSeq, read: true },
    { ...newerDmNoSeq, read: true },
  );
  expect(count).toHaveBeenLastCalledWith(0);
  stop();
});

it.each([
  ["still unread", 3, 1, {}],
  ["read meanwhile", 4, 0, {}],
  // Reading the channel says nothing about a thread's replies, and there is no per-thread read state.
  ["a thread reply, the channel read past it", 4, 1, { root: 7, reply: 2 }],
])("an @here that arrives during a pause is raised when it ends: %s", async (_case, read, times, inThread) => {
  vi.useFakeTimers();
  try {
    const until = Date.now() / 1000 + 60;
    const store = createAppStore();
    store.dispatch({ type: "chat_state", state: signedIn({ pause_until: until }, { read_seq: 3 }) });
    const notify = vi.fn();
    const stop = watchInbox(store, { notify, count: () => {} }, READER);
    store.dispatch({ type: "snapshot", workspaces: [], inbox: [] });
    store.dispatch(heardHere(1, { seq: 4, ...inThread }));
    await vi.advanceTimersByTimeAsync(0);
    expect(notify).not.toHaveBeenCalled();
    store.dispatch({ type: "chat_state", state: signedIn({ pause_until: until }, { read_seq: read }) });
    await vi.advanceTimersByTimeAsync(61_000);
    expect(notify).toHaveBeenCalledTimes(times);
    stop();
  } finally {
    vi.useRealTimers();
  }
});

it.each([
  ["a muted channel", signedIn({}, { muted: true }), 1],
  ["the level nothing", signedIn({ notify: "nothing" }), 1],
  ["a message from before the app started", signedIn(), -60],
])("an @here does not notify: %s", async (_why, state, at) => {
  const store = createAppStore();
  store.dispatch({ type: "chat_state", state });
  const notify = vi.fn();
  const chatMessages = vi.fn(READER.chatMessages);
  const stop = watchInbox(store, { notify, count: () => {} }, { ...READER, chatMessages });
  store.dispatch({ type: "snapshot", workspaces: [], inbox: [] });
  store.dispatch(heardHere(1, { seq: 4 }, at));
  await new Promise((resolve) => setTimeout(resolve));
  expect(chatMessages).not.toHaveBeenCalled();
  expect(notify).not.toHaveBeenCalled();
  stop();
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

it("announces only a PR's new failure through CI, dismissal, and a push", () => {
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
  expect(notify).toHaveBeenCalledTimes(0);
  snapshot({ ...opened, checks_state: "running" });
  snapshot({ ...opened, checks_state: "failed" }); // A worker is still busy.
  expect(notify).toHaveBeenCalledTimes(0);
  snapshot(failed); // Idle, so the failure surfaces.
  expect(notify).toHaveBeenCalledTimes(1);
  snapshot(); // The person dismisses the failure card.
  snapshot({ ...opened, checks_state: "failed" }); // A worker picks it up again.
  expect(notify).toHaveBeenCalledTimes(1);

  snapshot(); // The push is visible locally before the PR lookup catches up.
  stop();
  store = createAppStore();
  const stopRelaunched = watchInbox(store, sink);
  snapshot();
  snapshot({ ...opened, checks_state: "running" });
  snapshot({ ...opened, checks_state: "passed" });
  expect(notify).toHaveBeenCalledTimes(1);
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
  expect(notify).toHaveBeenCalledTimes(0);
  snapshot();
  snapshot({ ...next });
  expect(notify).toHaveBeenCalledTimes(0);

  const failed = { ...next, kind: "pr_failed", detail: "test failed" };
  snapshot(failed);
  expect(notify).toHaveBeenCalledTimes(1);
  snapshot(next);
  snapshot();
  snapshot({ ...failed });
  snapshot(next);
  expect(notify).toHaveBeenCalledTimes(1);
  snapshot({ ...failed, detail: "lint failed", pr_head_sha: "def" });
  expect(notify).toHaveBeenCalledTimes(1);
  snapshot({ ...next, checks_state: "passed" });
  snapshot(failed);
  expect(notify).toHaveBeenCalledTimes(2);
  stop();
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
    const notify = vi.fn((_title: string, _body: string, _link?: string, _session?: string,
      current?: () => boolean | { delivered: () => void }) => {
      const selected = current?.();
      if (typeof selected === "object") selected.delivered();
    });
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
