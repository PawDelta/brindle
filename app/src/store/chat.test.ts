import { act, cleanup, renderHook } from "@testing-library/react";
import { createElement, type ReactNode } from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { useChatSync, useChatWindow } from "../screens/Chat/useChat";
import { FakeDaemon } from "../test/fakeDaemon";
import type { ChatPostDTO, ChatStateDTO } from "./chat";
import { chatWindow, sendChatPending } from "./chat";
import { type Action, type AppState, createAppStore, initialState, reduce } from "./store";
import { StoreContext } from "./useStore";

const ME = { kind: "person", sub: "usr_me", handle: "me" };
const K1 = "1".repeat(32);

function daemonWithChat(): FakeDaemon {
  const first: ChatPostDTO = { seq: 1, at: 1, by: { kind: "person", sub: "usr_maya", handle: "maya" }, text: "morning" };
  return new FakeDaemon({ chat: {
    state: { on: true, org: "org_a", link: "live", me: { sub: "usr_me", handle: "me" }, conversations: [
      { conv: "c_general", type: "channel", name: "general", head: 1, read_seq: 1, version: 1 },
      { conv: "c_random", type: "channel", name: "random", head: 0, read_seq: 0, version: 1 },
    ] },
    messages: { c_general: [first], c_random: [] },
    threads: { "c_general:1": [{ seq: 1, root: 1, at: 2, by: ME, text: "it is" }] },
    pending: [], members: {}, people: [],
  } });
}

describe("chat_pages", () => {
  afterEach(cleanup);

  const conv = "c_general";

  it("re-reads a plan notice that arrives before the first conversation list", () => {
    const store = createAppStore();
    const before = store.getState().chat.reread;
    store.dispatch({ type: "stream", message: { type: "event", kind: "chat.changed", id: 1, ts: 1,
      repo_root: null, root_id: null, task_id: null, agent_id: null, workspace_id: null,
      payload: { org: "org_a", what: "plan", conv: "c_general" } } });
    expect(store.getState().chat.reread).toBe(before + 1);
  });

  it("keeps a delivered replay out of pending before the message syncs", async () => {
    const store = createAppStore();
    store.dispatch({ type: "chat_state", state: await daemonWithChat().client().chatState() });
    store.dispatch({ type: "chat_open", conv });
    const target = { conv, client_id: K1 };
    await sendChatPending(store, target, async () => ({ ...target, state: "sent" as const }), () => true);
    expect(chatWindow(store.getState().chat, conv)?.pending).toEqual([]);
  });

  it("refreshes and removes reaction data on an existing message", async () => {
    const store = createAppStore();
    const client = daemonWithChat().client();
    store.dispatch({ type: "chat_state", state: await client.chatState() });
    store.dispatch({ type: "chat_open", conv });
    const { gen, opened } = store.getState().chat;
    const page = await client.chatMessages(conv);
    store.dispatch({ type: "chat_page", conv, page, gen, opened, asked: 0, through: 1 });
    store.dispatch({ type: "stream", message: { type: "event", kind: "chat.changed", id: 1, ts: 1,
      repo_root: null, root_id: null, task_id: null, agent_id: null, workspace_id: null,
      payload: { org: "org_a", what: "message", conv, seq: 2 } } });
    const reactions = [{ emoji: "👍", count: 1, me: true, subs: [ME.sub] }];
    const reacted = { ...page, have: 2, head: 2,
      messages: [{ ...page.messages![0], reactions }] };
    store.dispatch({ type: "chat_page", conv, page: reacted, gen, opened, asked: 2, through: 2 });
    const window = chatWindow(store.getState().chat, conv);
    expect(window?.messages[0].reactions).toEqual(reactions);
    expect(window?.stale).toBe(false);
    store.dispatch({ type: "chat_page", conv, page: { ...page, have: 3, head: 3 }, gen, opened, asked: 3, through: 3 });
    expect(chatWindow(store.getState().chat, conv)?.messages[0].reactions).toBeUndefined();
  });

  function pendingRead() {
    let finish!: (state: ChatStateDTO) => void;
    const promise = new Promise<ChatStateDTO>((resolve) => { finish = resolve; });
    return { promise, finish };
  }

  it.each(["known", "startup", "other org"])("guards a GET begun before a removal (%s)", async (phase) => {
    const client = daemonWithChat().client();
    const state = await client.chatState();
    const store = createAppStore();
    if (phase === "known") store.dispatch({ type: "chat_state", state });
    const first = pendingRead();
    const second = pendingRead();
    client.chatState = () => first.promise;
    renderHook(() => useChatSync(client, store));
    await act(async () => {});
    client.chatState = () => second.promise;
    await act(async () => store.dispatch({ type: "stream", message: {
      type: "event", kind: "chat.changed", id: 1, ts: 1, repo_root: null, root_id: null,
      task_id: null, agent_id: null, workspace_id: null,
      payload: { org: phase === "other org" ? "org_b" : state.org, what: "conv", conv, removed: true },
    } }));
    await act(async () => first.finish(state));
    if (phase === "other org") expect(store.getState().chat.convs[conv]).toBeDefined();
    else expect.soft(store.getState().chat.convs[conv]).toBeUndefined();
    if (phase === "startup") {
      const { gen } = store.getState().chat;
      const chat = { org: "org_a", conv, key: "chat:c_general:1", seq: 1 };
      const snapshot: Action = { type: "snapshot", workspaces: [], chatOwner: { gen, org: chat.org, sub: ME.sub },
        inbox: [{ kind: "chat_mention", reason: "Mention", excerpt: "private", chat }] };
      // The replacement GET may never succeed. Even if it returns an empty list,
      // the first owned Inbox still cannot restore the revoked excerpt.
      store.dispatch(snapshot);
      expect.soft(store.getState().inbox).toHaveLength(0);
      await act(async () => second.finish({ ...state, conversations: [] }));
      expect(store.getState().chat.me?.sub).toBe(ME.sub);
      store.dispatch(snapshot);
      expect(store.getState().inbox).toHaveLength(0);
      store.dispatch({ type: "chat_state", state });
      store.dispatch(snapshot);
      expect(store.getState().inbox).toHaveLength(1);
    } else await act(async () => second.finish(state));
    expect(store.getState().chat.convs[conv]).toBeDefined();
  });

  it("remembers the first account through an incomplete update before chat loads", async () => {
    const client = daemonWithChat().client();
    const state = await client.chatState();
    const store = createAppStore();
    const partial = { signed_in: true, org_id: state.org };
    store.dispatch({ type: "account", account: { ...partial, subject: ME.sub } });
    const first = pendingRead();
    const second = pendingRead();
    client.chatState = () => first.promise;
    renderHook(() => useChatSync(client, store));
    await act(async () => {});
    const before = store.getState().chat;
    act(() => store.dispatch({ type: "account", account: partial }));
    expect(store.getState().chat).toBe(before);
    client.chatState = () => second.promise;
    await act(async () => store.dispatch({ type: "account", account: { ...partial, subject: "other" } }));
    await act(async () => first.finish(state));
    expect(store.getState().chat.on).toBe(false);
    expect(store.getState().chat.gen).toBeGreaterThan(before.gen);
    await act(async () => second.finish({ ...state, me: { sub: "other" } }));
    expect(store.getState().chat.me?.sub).toBe("other");
  });

  it("accepts the newer connected read after an overlapping connecting response", async () => {
    const client = daemonWithChat().client();
    const state = await client.chatState();
    const store = createAppStore();
    store.dispatch({ type: "chat_state", state });
    const first = pendingRead();
    const second = pendingRead();
    client.chatState = () => first.promise;
    renderHook(() => useChatSync(client, store));
    await act(async () => {});
    client.chatState = () => second.promise;
    await act(async () => store.dispatch({ type: "stream", message: { type: "resnapshot", reason: "events_lost" } }));
    await act(async () => first.finish({ on: true, org: state.org, link: "connecting" }));
    expect(store.getState().chat.me).toBeNull();
    await act(async () => second.finish(state));
    expect(store.getState().chat.me?.sub).toBe(ME.sub);
    expect(store.getState().chat.convs[conv]).toBeDefined();
  });

  it("drops chat immediately on signout and fences a late read across the same person's return", async () => {
    const client = daemonWithChat().client();
    const store = createAppStore();
    const account = { signed_in: true, subject: ME.sub, org_id: "org_a" };
    store.dispatch({ type: "account", account });
    const state = await client.chatState();
    store.dispatch({ type: "chat_state", state });
    store.dispatch({ type: "chat_open", conv });
    const before = store.getState().chat;
    store.dispatch({ type: "account", account: { ...account } });
    expect(store.getState().chat).toBe(before);
    const pending = pendingRead();
    client.chatState = () => pending.promise;
    renderHook(() => useChatSync(client, store));
    await act(async () => {});
    act(() => store.dispatch({ type: "account", account: { signed_in: false } }));
    const cleared = store.getState().chat;
    expect(cleared.gen).toBeGreaterThan(before.gen);
    expect(cleared.on).toBe(false);
    expect(cleared.me).toBeNull();
    expect(cleared.convs[conv]).toBeUndefined();
    expect(cleared.open[conv]).toBeUndefined();
    act(() => store.dispatch({ type: "account", account: { signed_in: false } }));
    expect(store.getState().chat).toBe(cleared);

    const returning = pendingRead();
    client.chatState = () => returning.promise;
    await act(async () => store.dispatch({ type: "account", account }));
    await act(async () => pending.finish(state));
    expect(store.getState().chat.on).toBe(false);
    await act(async () => returning.finish(state));
    expect(store.getState().chat.convs[conv]).toBeDefined();
    expect(store.getState().chat.gen).toBeGreaterThan(before.gen);
  });

  async function open(channel = conv) {
    const daemon = daemonWithChat();
    const client = daemon.client();
    const store = createAppStore();
    store.dispatch({ type: "chat_state", state: await client.chatState() });
    const { result } = renderHook(() => useChatWindow(client, channel), {
      wrapper: ({ children }: { children: ReactNode }) => createElement(StoreContext.Provider, { value: store }, children),
    });
    await act(async () => {});
    expect(result.current.window?.stale).toBe(false);
    expect(result.current.window?.newest).toBe(channel === conv ? 1 : 0);
    const arrive = async (seq: number) => {
      const message = daemon.chatArrive(channel, { seq, at: seq, by: ME, text: "new" });
      await act(async () => { store.dispatch({ type: "stream", message }); });
      return result.current.window!;
    };
    return { chat: daemon.data.chat!, arrive };
  }

  it.each([conv, "c_random"])("drains a burst beyond the page limit on one event in %s", async (channel) => {
    const { chat, arrive } = await open(channel);
    const rows = chat.messages[channel];
    for (let seq = rows.length + 1; seq <= 220; seq++) rows.push({ seq, at: seq, by: ME, text: "burst" });
    const window = await arrive(221);
    expect(window.messages).toHaveLength(221);
    expect(window.newest).toBe(221);
    expect(window.stale).toBe(false);
  });

  it("reconciles a delete and a new post on one event", async () => {
    const { chat, arrive } = await open();
    chat.messages[conv] = [{ seq: 1, deleted: true }];
    const window = await arrive(3);
    expect(window.newest).toBe(3);
    expect(window.messages[0].deleted).toBe(true);
    expect(window.messages[0].text).toBeFalsy();
  });

  it("evicts cached posts below the retention floor", async () => {
    const { chat, arrive } = await open();
    chat.messages[conv] = [];
    chat.state.conversations![0].floor = 2;
    expect((await arrive(2)).messages.map((m) => m.seq)).toEqual([2]);
  });
});

describe("retention_windows", () => {
  afterEach(cleanup);

  /* The daemon's offline sweep deletes aged rows and publishes chat.changed `message` with no conv. A
     channel window and a thread window already open must lose the expired posts without navigating away. */
  it.each(["sweep", "lost_retention"])("replaces open channel and thread windows on %s", async (trigger) => {
    const daemon = daemonWithChat();
    const chat = daemon.data.chat!;
    chat.messages.c_general.push({ seq: 2, at: 2, by: ME, text: "recent" });
    chat.threads["c_general:1"].push({ seq: 2, root: 1, at: 3, by: ME, text: "reply" });
    const client = daemon.client();
    const store = createAppStore();
    await client.chatPost("c_general", { text: "queued", client_id: K1 });
    store.dispatch({ type: "chat_state", state: await client.chatState() });
    const wrapper = ({ children }: { children: ReactNode }) => createElement(StoreContext.Provider, { value: store }, children);
    const channel = renderHook(() => useChatWindow(client, "c_general"), { wrapper });
    const thread = renderHook(() => useChatWindow(client, "c_general", 1), { wrapper });
    await act(async () => {});
    expect(channel.result.current.window?.messages.map((m) => m.seq)).toEqual([1, 2]);
    expect(thread.result.current.window?.messages.map((m) => m.seq)).toEqual([1, 2]);

    // The sweep: seq 1 (and the thread's first reply) expired; no floor moves.
    chat.messages.c_general = chat.messages.c_general.filter((m) => m.seq !== 1);
    chat.threads["c_general:1"] = chat.threads["c_general:1"].filter((m) => m.seq !== 1);
    const event = trigger === "lost_retention"
      ? { type: "resnapshot", reason: "events_lost" } as const
      : daemon.publish("chat.changed", { payload: { org: "org_a", what: "message" } });
    await act(async () => {
      store.dispatch({ type: "stream", message: event });
      expect(store.getState().chat.open.c_general.pending.map((p) => p.client_id)).toEqual([K1]);
    });

    expect(channel.result.current.window?.stale).toBe(false);
    expect(thread.result.current.window?.stale).toBe(false);
    expect(channel.result.current.window?.messages.map((m) => m.seq)).toEqual([2]);
    expect(thread.result.current.window?.messages.map((m) => m.seq)).toEqual([2]);
  });
});

describe("the chat slice", () => {
  it("does not replace a complete direct count with an earlier partial read", () => {
    vi.useFakeTimers();
    try {
      let s: AppState = initialState;
      const dispatch = (a: Action) => (s = reduce(s, a));
      dispatch({ type: "chat_state", state: { on: true, org: "org_a", me: { sub: "usr_me" },
        conversations: [{ conv: "d_jon", type: "dm", head: 10, read_seq: 3, unread: true, unread_messages: 4, behind: false }] } });
      const before = s.chat.reread;
      dispatch({ type: "chat_read", conv: "d_jon", read_seq: 6, mentions: 0, head: 10, unread: true, unread_messages: 1, behind: true });
      expect(s.chat.convs.d_jon.unread_messages).toBeUndefined();
      expect(s.chat.reread).toBe(before + 1);
    } finally { vi.useRealTimers(); }
  });
  it("a read answer from before a refresh does not pass its count off as the refreshed direct conversation's", () => {
    let s: AppState = initialState;
    const dispatch = (a: Action) => (s = reduce(s, a));
    dispatch({ type: "chat_state", state: { on: true, org: "org_a", link: "live", me: { sub: "usr_me", handle: "me" },
      conversations: [{ conv: "d_jon", type: "dm", head: 10, read_seq: 9, unread: true, unread_messages: 1, version: 1 }] } });
    // The read of 10 is on its way when Jon writes again, and the rows are read again before it answers.
    dispatch({ type: "chat_conv", conv: "d_jon", row: { ...s.chat.convs.d_jon, head: 11, unread_messages: 2 } });
    const before = s.chat.reread;
    dispatch({ type: "chat_read", conv: "d_jon", read_seq: 10, mentions: 0, head: 10, unread: false, unread_messages: 0 });
    // Its 0 was counted up to 10: of 11 it says nothing, so the count is unknown and is asked for again.
    expect(s.chat.convs.d_jon).toMatchObject({ read_seq: 10, unread: true });
    expect(s.chat.convs.d_jon.unread_messages).toBeUndefined();
    expect(s.chat.reread).toBe(before + 1);
  });

  it("keeps a newer read when an older conversation snapshot arrives", () => {
    const row = { conv: "c_general", type: "channel", head: 3, read_seq: 2, unread: true, mentions: 1 };
    const state = { on: true, org: "org_a", me: { sub: "usr_me" }, conversations: [row] };
    let s = reduce(initialState, { type: "chat_state", state });
    s = reduce(s, { type: "chat_read", conv: row.conv, read_seq: 3, head: 3, mentions: 0, unread: false });
    const older = { ...row, head: 2, read_seq: 1 };
    s = reduce(s, { type: "chat_state", state: { ...state, conversations: [older] } });
    expect(s.chat.convs.c_general).toMatchObject({ head: 3, read_seq: 3, unread: false, mentions: 0 });
    s = reduce(s, { type: "chat_conv", conv: row.conv, row: older });
    expect(s.chat.convs.c_general).toMatchObject({ head: 3, read_seq: 3, unread: false, mentions: 0 });
    s = reduce(s, { type: "chat_read", conv: row.conv, read_seq: 2, head: 3, mentions: 1, unread: true });
    expect(s.chat.convs.c_general).toMatchObject({ read_seq: 3, unread: false, mentions: 0 });
  });

  it("c1 a message arriving by event lands in the open channel once, and an answer for a window since left or moved from is dropped", async () => {
    const daemon = daemonWithChat();
    const client = daemon.client();
    let s: AppState = initialState;
    const dispatch = (a: Action) => (s = reduce(s, a));
    dispatch({ type: "chat_state", state: await client.chatState() });

    // The screen opens the channel, reads it, and sends a message, which waits in the outbox.
    dispatch({ type: "chat_open", conv: "c_general" });
    const read = async (after?: number) => {
      const w = chatWindow(s.chat, "c_general")!;
      const asked = s.chat.convs.c_general.head ?? 0;
      const page = await client.chatMessages("c_general", after ? { after } : {});
      dispatch({ type: "chat_page", conv: "c_general", page, gen: s.chat.gen, asked, opened: w.opened });
    };
    await read();
    await client.chatPost("c_general", { text: "the cache is warm", client_id: K1 });
    await read();
    expect(chatWindow(s.chat, "c_general")!.pending.map((p) => p.client_id)).toEqual([K1]);

    // It comes back from the server carrying its key; the bus says so, twice (a replay after a drop).
    const mine: ChatPostDTO = { seq: 2, at: 3, by: ME, text: "the cache is warm", client_id: K1, mine: true };
    const event = daemon.chatArrive("c_general", mine);
    dispatch({ type: "stream", message: event });
    expect(chatWindow(s.chat, "c_general")!.stale).toBe(true);
    await read(chatWindow(s.chat, "c_general")!.newest);
    dispatch({ type: "stream", message: event });
    await read(1);
    const w = chatWindow(s.chat, "c_general")!;
    expect(w.messages.map((m) => m.text)).toEqual(["morning", "the cache is warm"]);    // once, in order
    expect(w.pending).toEqual([]);
    expect(w.stale).toBe(false);

    // An answer for a channel the person has left is dropped, and so is one for a thread they moved from.
    dispatch({ type: "chat_open", conv: "c_random" });
    const opened = chatWindow(s.chat, "c_random")!.opened;
    const late = client.chatMessages("c_random");
    await client.chatRemoveMember("c_random", "usr_me");
    dispatch({ type: "chat_conv", conv: "c_random", row: null });
    dispatch({ type: "chat_page", conv: "c_random", page: await late, gen: s.chat.gen, asked: 0, opened });
    expect(chatWindow(s.chat, "c_random")).toBeUndefined();

    dispatch({ type: "chat_open", conv: "c_general", root: 1 });
    const thread = chatWindow(s.chat, "c_general", 1)!.opened;
    const lateThread = client.chatThread("c_general", 1);
    dispatch({ type: "chat_close", conv: "c_general", root: 1 });
    dispatch({ type: "chat_open", conv: "c_general", root: 2 });
    dispatch({ type: "chat_open", conv: "c_general", root: 1 });                     // and back again: a new opening
    dispatch({ type: "chat_page", conv: "c_general", root: 1, page: await lateThread, gen: s.chat.gen, asked: 0, opened: thread });
    expect(chatWindow(s.chat, "c_general", 1)!.messages).toEqual([]);

    // Reconnect reports only a higher floor. Both loaded rows and delayed reads predate it.
    const conv = "c_general";
    const { gen } = s.chat;
    const channelPage = { type: "chat_page", conv, gen, asked: 2, opened: w.opened,
      page: await client.chatMessages(conv) } as const;
    const threadPage = { type: "chat_page", conv, root: 1, gen, asked: 0,
      opened: chatWindow(s.chat, conv, 1)!.opened, page: await lateThread } as const;
    dispatch(threadPage);
    expect(chatWindow(s.chat, conv, 1)!.messages).toHaveLength(1);
    const other = chatWindow(s.chat, conv, 2);
    const state = { ...await client.chatState(), conversations: [{ ...s.chat.convs[conv], floor: 2 }] };
    dispatch({ type: "chat_state", state });
    expect(chatWindow(s.chat, conv)!.messages.some((m) => m.seq < 2)).toBe(false);
    expect(chatWindow(s.chat, conv, 1)!.messages).toEqual([]);
    expect(chatWindow(s.chat, conv, 2)).toBe(other);
    const refreshed = s.chat;
    dispatch(channelPage);
    dispatch(threadPage);
    expect(s.chat).toBe(refreshed);
  });
});
