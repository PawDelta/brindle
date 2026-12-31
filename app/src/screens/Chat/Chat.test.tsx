import { act, cleanup, fireEvent, render, renderHook, screen, waitFor, within } from "@testing-library/react";
import { useState } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import App from "../../App";
import { DaemonClient, DaemonError, type AnalysisDocDetail, type SharedDesign } from "../../api/client";
import { ONBOARDED_KEY } from "../../api/providers";
import type { AppUpdates } from "../../api/tauri";
import { AppUpdateProvider } from "../../components/AppUpdateBanner";
import { Sidebar } from "../../components/Sidebar";
import type { Route } from "../../routes";
import { convMark, isHeld, threadKey, type ChatConvDTO, type ChatPendingDTO, type ChatPostDTO, type ChatPageDTO, type ChatPrincipalDTO, type ChatStateDTO } from "../../store/chat";
import { SessionsContext, SessionsProvider, type SessionsFeed } from "../../store/sessions";
import { plansPanelOpen, savePlansPanelOpen } from "../../store/storage";
import { createAppStore } from "../../store/store";
import { StoreContext } from "../../store/useStore";
import { UsageProvider } from "../../store/usage";
import { BASE_URL, FakeDaemon, TOKEN } from "../../test/fakeDaemon";
import { REPO } from "../../test/fixtures";
import { connectDaemon, inTestContext, renderApp } from "../../test/harness";
import { clearChatDrafts } from "../Session/Chat/Composer";
import { Notifications } from "../Settings/Notifications";
import { DirectPeopleProvider } from "./sidebarPeople";
import { ChannelView, LINK_GRACE_MS, useReadMarker } from "./ChannelView";
import { ChannelsPage } from "./ChannelsPage";
import { PendingRow, useChatSend } from "./Pending";
import { MessageRow } from "./MessageRow";
import { PersonCard } from "./PersonCard";
import { useChatWindow, WINDOW } from "./useChat";

afterEach(cleanup);
// What the app keeps on this machine: each test starts from none.
beforeEach(() => {
  localStorage.clear();
  vi.stubGlobal("innerWidth", 1280);   // wide enough for a panel beside the conversation
});

const message = (seq: number, text: string, extra: Partial<ChatPostDTO> = {}): ChatPostDTO =>
  ({ id: `m${seq}`, seq, at: 1765238400 + seq, by: { kind: "person", sub: "u_maya", device: "d_maya" }, text, kind: "message", ...extra });

/** A daemon with one channel whose messages a test adds to, and the bus listener the screen registers. */
function fakeChat(messages: ChatPostDTO[]) {
  let listener: ((event: { kind: string; payload: Record<string, unknown> }) => void) | null = null;
  const reads: string[] = [];
  const client = {
    docs: async () => ({ docs: [] }),
    chatChannelPlans: async () => ({ plans: [] }),
    chatState: async () => ({ on: true, link: "live", org: "org_a", me: { sub: "usr_me", handle: "me" },
                              conversations: [{ conv: "c_general", type: "channel", name: "general", head: messages.length }] }),
    chatMessages: async (conv: string, query: { after?: number } = {}): Promise<ChatPageDTO> => {
      reads.push(`${conv}:${query.after ?? 0}`);
      return { messages: messages.filter((m) => m.seq > (query.after ?? 0) && !m.root), pending: [], more: false,
               have: messages.length, head: messages.length, floor: 0 };
    },
    chatThread: async (_conv: string, root: number): Promise<ChatPageDTO> =>
      ({ messages: messages.filter((m) => m.root === root), pending: [], more: false }),
    // The read marker, sent when the channel is in front (a test before this one may have left focus here).
    chatRead: async (conv: string, seq: number) => ({ conv, read_seq: seq, mentions: 0 }),
    onBus: (fn: typeof listener) => { listener = fn; return () => { listener = null; }; },
  };
  const emit = (payload: Record<string, unknown>) => listener?.({ kind: "chat.changed", payload });
  return { client: client as unknown as DaemonClient, emit, reads };
}

describe("Chat", () => {
  it("an @here you sent says how many it reached: the channel's people but you and @brindle", async () => {
    const rows = [message(1, "first")];
    const { client, emit } = fakeChat(rows);
    const person = (sub: string, handle: string, extra = {}) => ({ kind: "person", sub, handle, member: true, ...extra });
    const chatPeople = async () => ({ people: [person("usr_me", "me"), person("u_maya", "maya", { name: "Maya" }), person("u_jon", "jon"),
      person("brindle", "brindle", { ai: true }), person("u_lena", "lena", { member: false })] });
    const chatPost = vi.fn(async (_conv: string, body: { client_id: string; text: string }) =>
      ({ client_id: body.client_id, conv: "c_general", text: body.text, state: "waiting" as const }));
    render(<ChannelView client={{ ...client, chatPeople, chatPost } as unknown as DaemonClient} conv="c_general" navigate={vi.fn()} />);
    await screen.findByText("Maya");                                    // the channel's people are read
    const input = await screen.findByPlaceholderText("Message #general");
    fireEvent.change(input, { target: { value: "@here ship it" } });
    await act(async () => { fireEvent.keyDown(input, { key: "Enter" }); });
    await waitFor(() => expect(chatPost).toHaveBeenCalled());
    rows.push(message(2, "@here ship it", { by: { kind: "person", sub: "usr_me" }, mine: true, to: [{ here: true }],
      client_id: chatPost.mock.calls[0][1].client_id }));
    await act(async () => { emit({ org: "org_a", what: "message", conv: "c_general", seq: 2 }); });
    await waitFor(() => expect(document.querySelector('[data-note="here"]')?.getAttribute("data-count")).toBe("2"));
  });

  it.each(["chat", "inbox"] as const)("returns to the narrow %s when its sidebar row is picked with a plan preview open", async (surface) => {
    localStorage.setItem(ONBOARDED_KEY, "1");
    vi.stubGlobal("innerWidth", 1159);
    const layoutReads = new Map<Element, (width: number) => void>();
    if (surface === "inbox") vi.stubGlobal("ResizeObserver", class {
      constructor(private callback: ResizeObserverCallback) {}
      observe(target: Element) {
        const measure = (width: number) => this.callback(
          [{ target, contentRect: { width } } as ResizeObserverEntry], this as unknown as ResizeObserver);
        layoutReads.set(target, measure);
        measure(460);
      }
      disconnect() {}
    });
    try {
      const channel = { conv: "c_general", type: "channel", name: "general", head: 1 };
      const offer = { request: "wr_offer", kind: "work" as const, offer: "plan" as const, state: "submitted", conv: channel.conv,
        from: { kind: "person" as const, sub: "u_maya" }, to: { sub: "u_me" }, mine: "assignee" as const,
        title: "Update the cache", about: { plan: "doc_plan" }, actions: ["accept", "reject"] };
      const state = { on: true, link: "live" as const, org: "o_acme", me: { sub: "u_me" }, conversations: [channel] };
      const daemon = new FakeDaemon({
        inbox: [{ kind: "chat_work_request", reason: offer.title, inbox_group: "needs_you", item_key: "chat-req:wr_offer",
          chat: { key: "chat-req:wr_offer", org: state.org, conv: channel.conv, request: offer.request, waiting: true, offer: "plan" } }],
        chat: { state, messages: { [channel.conv]: [message(1, offer.title, { kind: "work_request", request: offer.request })] },
          threads: {}, pending: [], members: {}, people: [], requests: [offer] },
      });
      const { client, store, sync } = connectDaemon(daemon);
      const route = surface === "chat" ? { screen: "chat", conv: channel.conv } as const : { screen: "inbox" } as const;
      renderApp(<App store={store} client={client} refresh={sync.refresh} initialRoute={route} />);
      const section = await screen.findByRole("region", { name: surface === "chat" ? "#general" : "Inbox" });
      const card = await within(section).findByTestId("work-request");
      fireEvent.click(within(card).getByRole("button", { name: "View the plan" }));
      expect(screen.getByTestId("request-plan-panel")).toBeTruthy();
      expect(section.hidden).toBe(true);

      const sidebar = within(screen.getByRole("complementary", { name: "Sidebar" }));
      const pick = surface === "chat" ? sidebar.getByRole("button", { name: /^general/ }) : sidebar.getByTestId("inbox-link");
      fireEvent.click(pick);
      expect(screen.queryByTestId("request-plan-panel")).toBeNull();
      expect(section.hidden).toBe(false);

      vi.stubGlobal("innerWidth", 1160);
      act(() => window.dispatchEvent(new Event("resize")));
      if (surface === "inbox") act(() => layoutReads.get(screen.getByTestId("inbox-layout"))?.(840));
      fireEvent.click(within(card).getByRole("button", { name: "View the plan" }));
      const widePreview = screen.getByTestId("request-plan-panel");
      expect(section.hidden).toBe(false);
      fireEvent.click(pick);
      expect(screen.getByTestId("request-plan-panel")).toBe(widePreview);
    } finally {
      cleanup();
      vi.unstubAllGlobals();
    }
  });

  it("c1 a message arriving by event shows in the open channel without a reload", async () => {
    const rows = [message(1, "first")];
    const { client, emit, reads } = fakeChat(rows);
    render(<ChannelView client={client} conv="c_general" navigate={vi.fn()} />);
    expect(await screen.findByText("first")).toBeTruthy();

    rows.push(message(2, "second"));
    await act(async () => { emit({ org: "org_a", what: "message", conv: "c_general", seq: 2 }); });
    expect(await screen.findByText("second")).toBeTruthy();
    expect(screen.getAllByText("first")).toHaveLength(1);             // no second copy
    expect(reads.at(-1)).toBe("c_general:1");                         // read after the newest, not reloaded
  });

  it("marks a viewed chat read", async () => {
    const observed = new Map<Element, () => void>();
    vi.stubGlobal("ResizeObserver", class {
      constructor(private resize: () => void) {}
      observe(target: Element) { observed.set(target, this.resize); }
      unobserve(target: Element) { observed.delete(target); }
      disconnect() { for (const [el, cb] of observed) if (cb === this.resize) observed.delete(el); }
    });
    const focus = vi.spyOn(document, "hasFocus").mockReturnValue(false);
    try {
      const store = createAppStore();
      const { client } = fakeChat([message(1, "last message\n\n" + "line\n".repeat(20) + "last line")]);
      store.dispatch({ type: "chat_state", state: await client.chatState() });
      render(<StoreContext.Provider value={store}><ChannelView client={client} conv="c_general" navigate={vi.fn()} /></StoreContext.Provider>);
      await screen.findByText("last message");
      const mark = () => convMark(store.getState().chat.convs.c_general).state;
      expect(mark()).toBe("unread");
      const log = screen.getByRole("log", { name: "Messages" });
      let height = 300;
      Object.defineProperty(log, "scrollHeight", { get: () => height });
      log.scrollTop = height;
      fireEvent.scroll(log);
      const resize = () => act(() => {
        for (const [el, callback] of observed) if (log.contains(el)) callback();
      });
      // The scroll event from pinning the list can arrive after a message expands.
      fireEvent.click(within(log).getByRole("button", { name: "Show more", expanded: false }));
      height = 500;
      fireEvent.scroll(log);
      expect(mark()).toBe("unread");
      focus.mockReturnValue(true);
      await act(async () => { resize(); });
      expect(log.scrollTop).toBe(500);
      expect(mark()).toBe("none");

      const { gen, open: windows } = store.getState().chat;
      const arrive = (seq: number) => act(async () => {
        store.dispatch({ type: "chat_page", conv: "c_general", gen, opened: windows.c_general.opened, asked: seq,
          page: { messages: [message(seq, `new message ${seq}`)], pending: [], have: seq, head: seq, more: false } });
      });
      log.scrollTop = 400; // Native scroll anchoring can lower the offset when the oldest row drops out.
      height = 700;
      await arrive(2);
      expect(log.scrollTop).toBe(700);
      expect(store.getState().chat.convs.c_general.read_seq).toBe(2);

      fireEvent.scroll(log, { target: { scrollTop: 400 } });
      height = 900;
      await arrive(3);
      expect(log.scrollTop).toBe(400);
      expect(store.getState().chat.convs.c_general.read_seq).toBe(2);
    } finally {
      cleanup();
      focus.mockRestore();
      vi.unstubAllGlobals();
    }
  });

  it("shows the sender once per consecutive run, even when two senders share a name", async () => {
    const maya = { kind: "person", sub: "u_maya", name: "Maya" } as const;
    const other = { ...maya, sub: "u_other" };
    const { client } = fakeChat([
      message(1, "first", { by: maya }),
      message(2, "continuation", { by: { ...maya, device: "another-device" } }),
      message(3, "same name, different person", { by: other }),
      message(4, "Maya again", { by: maya }),
      message(5, "after lunch", { by: maya, at: 1765238400 + 60 * 60 }),
    ]);
    render(<ChannelView client={client} conv="c_general" navigate={vi.fn()} />);
    await screen.findByText("Maya again");
    const rows = screen.getAllByTestId("message-row");
    expect(rows.map((row) => row.querySelector("[data-avatar]") !== null)).toEqual([true, false, true, true, true]);
    expect(rows.map((row) => within(row).queryByRole("button", { name: "Maya" }) !== null)).toEqual([true, false, true, true, true]);
  });

  it("c1 a reply opens in the thread panel", async () => {
    savePlansPanelOpen(true);
    const answer = message(2, "the answer", {
      root: 1, by: { kind: "brindle" }, notices: [{ type: "not_member", handle: "maya", offer: "add" }],
    });
    const rows = [message(1, "## the [question](https://example.org) is about **cached** reads", { replies: 1 }), answer, message(2, "another post")];
    const { client, emit } = fakeChat(rows);
    render(<ChannelView client={client} conv="c_general" navigate={vi.fn()} />);
    const opener = await screen.findByTestId("reply-box");
    expect(screen.getByTestId("plans-panel")).toBeTruthy();
    fireEvent.click(opener);
    const panel = await screen.findByTestId("thread-panel");
    expect(screen.queryByTestId("plans-panel")).toBeNull();
    expect(document.activeElement).toBe(within(panel).getByRole("textbox"));
    expect(panel.textContent).toContain("the answer");
    expect(panel.querySelector('[data-notice="not_member"]')).toBeTruthy();
    expect(within(panel).queryByTestId("notice-add")).toBeNull();
    expect(within(panel).getByTestId("thread-title")).toBeTruthy();
    expect(opener.closest("[data-thread-open]")).toBeTruthy();
    expect(screen.getAllByTestId("message-row").filter((row) => row.hasAttribute("data-thread-open"))).toHaveLength(1);
    const summary = screen.getByTestId("reply-box");
    const replyTime = summary.querySelector("time");
    expect(replyTime?.dateTime).toBe(new Date(answer.at! * 1000).toISOString());
    const threadTimes = [...panel.querySelectorAll("time")];
    expect(threadTimes).toHaveLength(2);
    for (const time of [replyTime!, ...threadTimes]) {
      const clock = new Date(time.dateTime).toLocaleTimeString(undefined, { hour: "numeric", minute: "2-digit" });
      expect(time.textContent).toEqual(expect.stringContaining(` ${clock}`));
    }
    fireEvent.click(within(panel).getByRole("button", { name: "Close thread" }));
    expect(screen.queryByTestId("thread-panel")).toBeNull();
    expect(screen.getByTestId("plans-panel")).toBeTruthy();
    expect(document.activeElement).toBe(opener);
    expect(opener.closest("[data-thread-open]")).toBeNull();

    const reply = screen.getByRole("button", { name: "Reply" });
    fireEvent.click(reply);
    rows[2] = { ...rows[2], replies: 1 };
    await act(async () => { emit({ org: "org_a", what: "message", conv: "c_general", seq: 2 }); });
    const replaced = screen.getAllByTestId("reply-box")[1];
    expect(reply.isConnected).toBe(false);
    fireEvent.click(within(screen.getByTestId("thread-panel")).getByRole("button", { name: "Close thread" }));
    expect(document.activeElement).toBe(replaced);
  });

  it.each([["another repository", "github.com/acme/other", 1], ["the linked repository", "github.com/acme/search", 0]] as const)(
    "notes in the header that no session of yours is in the channel's repository: a session in %s", async (_case, address, noted) => {
      const { client } = fakeChat([]);
      const chatState = await client.chatState();
      client.chatState = async () => ({ ...chatState, conversations: [{ conv: "c_general", type: "channel", name: "general", links: [{ address: "github.com/acme/search" }] }] });
      const chatRepos = vi.fn(async () => ({ repos: [{ repo_root: "/work", address }] }));
      client.chatRepos = chatRepos;
      const feed = { repos: [{ repo_root: "/work", name: "work" }], sessions: { "/work": [{ id: "s1" }] } } as unknown as SessionsFeed;
      render(<SessionsContext.Provider value={feed}><ChannelView client={client} conv="c_general" navigate={vi.fn()} /></SessionsContext.Provider>);
      await waitFor(() => expect(chatRepos).toHaveBeenCalled());
      await act(async () => { await chatRepos.mock.results[0].value; });
      expect(document.querySelectorAll('[data-note="no-sessions"]')).toHaveLength(noted);
    });

  it("keeps Plans hidden when changing channels until the header opens them again", async () => {
    savePlansPanelOpen(true);
    const { client } = fakeChat([]);
    const chatState = await client.chatState();
    client.chatState = async () => ({ ...chatState, conversations: [...chatState.conversations ?? [], { conv: "c_second", type: "channel", name: "second" }] });
    const navigate = vi.fn();
    const show = (conv: string) => <ChannelView client={client} conv={conv} navigate={navigate} />;
    const view = render(show("c_general"));
    const panel = await screen.findByTestId("plans-panel");
    fireEvent.click(within(panel).getByRole("button", { name: "Hide plans" }));
    expect(screen.queryByTestId("plans-panel")).toBeNull();
    expect(document.activeElement).toBe(screen.getByRole("button", { name: "Plans" }));

    view.rerender(show("c_second"));
    const channel = await screen.findByRole("region", { name: "#second" });
    expect(screen.queryByTestId("plans-panel")).toBeNull();
    fireEvent.click(within(channel).getByRole("button", { name: "Plans" }));
    expect(within(screen.getByTestId("plans-panel")).getByRole("heading", { name: "Plans" })).toBeTruthy();
  });

  it.each([true, false])("replaces the conversation with either rail in a narrow window (wide Plans preference: %s)", async (wideOpen) => {
    savePlansPanelOpen(wideOpen);
    vi.stubGlobal("innerWidth", 1159);
    clearChatDrafts();
    try {
      const plan = { id: "stuck-plan", title: "Rebuild indexes", kind: "plan", scope: { kind: "org", id: "org_a" },
        updated_at: Date.now() / 1000 - 4 * 86_400 };
      const dm = { conv: "c_maya", type: "dm", name: "Maya" };
      const { client } = fakeChat([message(1, "a question", { replies: 1, library: [{ doc: plan.id, access: true }] })]);
      client.docs = async () => ({ docs: [plan] });
      client.doc = async () => ({ ...plan, files: [], mentions: [], shared_with: [], design: { reviewers: [{ sub: "u_maya" }] } });
      client.chatLibraryLinks = async () => ({ links: [{ doc: plan.id, access: true }] });
      client.sharedDesign = async () => ({ split: [], threads: [], teammate_names: { u_maya: "Maya" } } as unknown as SharedDesign);
      client.chatCreate = async () => dm;
      const navigate = vi.fn();
      const { rerender } = render(<ChannelView client={client} conv="c_general" navigate={navigate} />);
      const opener = await screen.findByTestId("reply-box");
      const plans = screen.getByRole("button", { name: "Plans" });
      const conversation = screen.getByRole("region", { name: "#general" });
      expect(screen.queryByTestId("plans-panel")).toBeNull();

      fireEvent.click(plans);
      const panel = screen.getByTestId("plans-panel");
      expect(conversation.hidden).toBe(true);
      expect(plansPanelOpen()).toBe(wideOpen);
      expect(document.activeElement).toBe(within(panel).getByRole("button", { name: "Back to conversation" }));
      fireEvent.click(document.activeElement!);
      expect(screen.queryByTestId("plans-panel")).toBeNull();
      expect(conversation.hidden).toBe(false);
      expect(document.activeElement).toBe(plans);
      expect(plansPanelOpen()).toBe(wideOpen);

      fireEvent.click(plans);
      fireEvent.click(await within(screen.getByTestId("plans-panel")).findByRole("button", { name: new RegExp(plan.title) }));
      const messageMaya = await within(screen.getByTestId("plans-panel")).findByRole("button", { name: "Message Maya" });
      await act(async () => { fireEvent.click(messageMaya); });
      expect(navigate).toHaveBeenCalledWith({ screen: "chat", conv: dm.conv });
      expect(screen.queryByTestId("plans-panel")).toBeNull();
      expect(conversation.hidden).toBe(false);
      expect(plansPanelOpen()).toBe(wideOpen);

      fireEvent.click(opener);
      const thread = screen.getByTestId("thread-panel");
      expect(conversation.hidden).toBe(true);
      expect(document.activeElement).toBe(within(thread).getByRole("textbox"));
      fireEvent.click(within(thread).getByRole("button", { name: "Back to conversation" }));
      expect(screen.queryByTestId("thread-panel")).toBeNull();
      expect(conversation.hidden).toBe(false);
      expect(document.activeElement).toBe(opener);

      fireEvent.click(plans);
      rerender(<ChannelView client={client} conv="c_general" at={1} navigate={navigate} />);
      expect(conversation.hidden).toBe(false);
      expect(screen.queryByTestId("plans-panel")).toBeNull();

      vi.stubGlobal("innerWidth", 1160);
      act(() => window.dispatchEvent(new Event("resize")));
      expect(!!screen.queryByTestId("plans-panel")).toBe(wideOpen);

      rerender(<ChannelView client={client} conv={dm.conv} navigate={navigate} />);
      const draft = await screen.findByRole<HTMLTextAreaElement>("textbox", { name: "Message Maya" });
      expect(draft.value).toContain(plan.title);
    } finally {
      cleanup();
      clearChatDrafts();
      vi.unstubAllGlobals();
    }
  });

  it("says why a channel's messages may be missing, and does not call it empty while it is unfilled", async () => {
    const { client } = fakeChat([]);
    let have = 0;
    client.chatMessages = async () => ({ messages: [], have, head: 1 });
    const store = createAppStore();
    const as = (link: ChatStateDTO["link"], behind = false): ChatStateDTO => ({ on: true, link, org: "org_a",
      me: { sub: "usr_me", handle: "me" }, conversations: [{ conv: "c_general", type: "channel", name: "general", behind }] });
    store.dispatch({ type: "chat_state", state: as("live", true) });
    render(<StoreContext.Provider value={store}><ChannelView client={client} conv="c_general" navigate={vi.fn()} /></StoreContext.Provider>);
    const empty = () => document.querySelector('[data-state="empty"]');
    const loading = () => document.querySelector('[data-state="loading"]');
    const notice = () => screen.queryByTestId("link-notice")?.dataset.state;
    await waitFor(() => expect(store.getState().chat.open.c_general?.loaded).toBe(true));
    expect(empty()).toBeNull();
    expect(loading()).toBeTruthy();
    await act(async () => store.dispatch({ type: "chat_state", state: as("live") }));
    expect(empty()).toBeNull();
    expect(loading()).toBeTruthy();
    have = 1;
    await act(async () => store.dispatch({ type: "stream", message: {
      type: "event", id: 1, ts: 1, kind: "chat.changed",
      payload: { org: "org_a", what: "message", conv: "c_general", seq: 1 },
      root_id: null, repo_root: null, agent_id: null, workspace_id: null, task_id: null,
    } }));
    await waitFor(() => expect(empty()).toBeTruthy());
    expect(loading()).toBeNull();

    vi.useFakeTimers();
    try {
      await act(async () => { store.dispatch({ type: "chat_state", state: as("connecting") }); });
      expect(notice()).toBeUndefined();                     // a normal start passes through this
      await act(async () => { vi.advanceTimersByTime(LINK_GRACE_MS); });
      expect(notice()).toBe("connecting");
      await act(async () => { store.dispatch({ type: "chat_state", state: as("offline") }); });
      expect(notice()).toBe("offline");
      await act(async () => { store.dispatch({ type: "chat_state", state: as("live", true) }); });
      expect(notice()).toBeUndefined();
      expect(empty()).toBeNull();
      expect(loading()).toBeTruthy();
      await act(async () => { vi.advanceTimersByTime(LINK_GRACE_MS); });
      expect(notice()).toBe("behind");
    } finally {
      vi.useRealTimers();
    }
  });
});

function deferred<T>() {
  let done!: (v: T) => void;
  const promise = new Promise<T>((r) => { done = r; });
  return { promise, done };
}

describe("Chat draft_isolation", () => {
  const as = (sub: string, org = "org_a"): ChatStateDTO => ({ on: true, link: "live", org, me: { sub, handle: sub },
    conversations: [{ conv: "c_general", type: "channel", name: "general", head: 2 }] });
  const open = (first: ChatStateDTO) => {
    const store = createAppStore();
    store.dispatch({ type: "chat_state", state: first });
    const { client } = fakeChat([message(1, "the question", { replies: 1 }), message(2, "the answer", { root: 1 })]);
    render(<StoreContext.Provider value={store}><ChannelView client={client} conv="c_general" thread={1} navigate={vi.fn()} /></StoreContext.Provider>);
    return store;
  };
  // The draft store outlives a render (it is module state): each test starts from none, whatever ran before it.
  beforeEach(clearChatDrafts);
  // By placeholder: cheap on a big page, where a role-and-name query is slow when runs share a CPU.
  const box = async (placeholder: string) => (await screen.findByPlaceholderText(placeholder)) as HTMLTextAreaElement;

  it("draft_isolation a saved thread whose root is brindle's suggestion card shows the replies, not the card", async () => {
    const store = createAppStore();
    store.dispatch({ type: "chat_state", state: as("usr_a") });
    const card = message(1, "Set a timeout on every HTTP call.", { replies: 1, kind: "suggestion", by: { kind: "brindle" }, rule: { suggestion: "sg_1" } });
    const { client } = fakeChat([card, message(2, "the answer", { root: 1 })]);
    render(<StoreContext.Provider value={store}><ChannelView client={client} conv="c_general" thread={1} navigate={vi.fn()} /></StoreContext.Provider>);
    const panel = await screen.findByTestId("thread-panel");
    await within(panel).findByText("the answer");
    expect(within(panel).queryByTestId("rule-suggestion")).toBeNull();
    expect(within(panel).queryByText("Set a timeout on every HTTP call.")).toBeNull();
  });

  it("draft_isolation a second person on the same channel and thread sees none of the first person's unsent text", async () => {
    const store = open(as("usr_a"));
    fireEvent.change(await box("Message #general"), { target: { value: "for a only" } });
    fireEvent.change(await box("Reply"), { target: { value: "a's reply" } });

    act(() => store.dispatch({ type: "chat_state", state: as("usr_b") }));   // a direct switch, no sign-out between
    expect((await box("Message #general")).value).toBe("");
    expect((await box("Reply")).value).toBe("");

    act(() => store.dispatch({ type: "chat_state", state: as("usr_a") }));   // and back: a's own drafts are still a's
    expect((await box("Message #general")).value).toBe("for a only");
    expect((await box("Reply")).value).toBe("a's reply");
  });

  it("draft_isolation the same person in another organization starts from empty drafts", async () => {
    const store = open(as("usr_a"));
    fireEvent.change(await box("Message #general"), { target: { value: "org a note" } });
    act(() => store.dispatch({ type: "chat_state", state: as("usr_a", "org_b") }));
    expect((await box("Message #general")).value).toBe("");
  });

  /* A request begun by the first person, still out when the second signs in directly, answers after. */
  it.each(["switch", "removed", "unmounted", "updated"])("stale_channel pending mute respects channel changes (%s)", async (change) => {
    const store = createAppStore();
    store.dispatch({ type: "chat_state", state: as("usr_a") });
    const conv = "c_general";
    const before = store.getState().chat.convs[conv];
    const prefs = deferred<ChatConvDTO>();
    const { client } = fakeChat([]);
    client.chatPrefs = () => prefs.promise;
    const view = render(<StoreContext.Provider value={store}><ChannelView client={client} conv={conv} navigate={vi.fn()} /></StoreContext.Provider>);
    const toggle = screen.getByTestId("mute-toggle");
    const label = toggle.textContent;
    fireEvent.click(toggle);
    if (change === "unmounted") view.unmount();
    if (change === "switch") act(() => store.dispatch({ type: "chat_state", state: as("usr_b") }));
    if (change === "removed") act(() => store.dispatch({ type: "chat_conv", conv, row: null }));
    if (change === "updated") act(() => store.dispatch({ type: "chat_conv", conv, row: { ...before, head: 9, name: "new" } }));
    const latest = store.getState().chat.convs[conv];
    await act(async () => prefs.done({ ...before, muted: true }));
    expect(store.getState().chat.convs[conv]).toEqual(change === "updated" ? { ...latest, muted: true } : latest);
    if (change === "updated") {
      expect(toggle.getAttribute("aria-pressed")).toBe("true");
      expect(toggle.textContent).toBe(label);
    }
  });

  it("stale_channel starting a group cannot reopen a destination removed while the direct conversation stays open", async () => {
    const store = createAppStore();
    const direct = { conv: "d_maya", type: "dm", name: "Maya" };
    const group = { conv: "d_group", type: "dm", name: "Maya and Jon" };
    store.dispatch({ type: "chat_state", state: { ...as("u_me"), conversations: [direct, group] } });
    const { client } = fakeChat([]);
    client.chatMembers = async () => ({ members: [{ sub: "u_me" }, { sub: "u_maya" }] });
    client.chatPeople = async () => ({ people: PEOPLE });
    const create = deferred<ChatConvDTO>();
    let started = false;
    client.chatCreate = () => { started = true; return create.promise; };
    const routes: Route[] = [];
    render(<StoreContext.Provider value={store}><ChannelView client={client} conv={direct.conv} navigate={(route) => routes.push(route)} /></StoreContext.Provider>);
    fireEvent.click(screen.getByRole("button", { name: "Members" }));
    await choose(await screen.findByTestId("principal-picker"), "u_jon");
    fireEvent.click(screen.getByRole("button", { name: "Start a group with them" }));
    expect(started).toBe(true);
    act(() => store.dispatch({ type: "chat_conv", conv: group.conv, row: null }));
    await act(async () => create.done(group));
    expect(store.getState().chat.convs).toEqual({ [direct.conv]: direct });
    expect(routes).toEqual([]);
  });

  it("failed_marker another look at the same end can mark it read after a failed PUT", async () => {
    vi.spyOn(document, "hasFocus").mockReturnValue(true);
    try {
      const store = createAppStore();
      store.dispatch({ type: "chat_state", state: as("usr_a") });
      const { client } = fakeChat([]);
      const first = deferred<void>();
      let attempts = 0;
      client.chatRead = async (conv, seq) => {
        const attempt = ++attempts;
        if (attempt === 1) await first.promise;
        if (attempt <= 2) throw new Error("offline");
        return { conv, read_seq: seq, mentions: 0 };
      };
      const { result } = renderHook(() => useReadMarker(client, { conv: "c_general" }), {
        wrapper: ({ children }) => <StoreContext.Provider value={store}>{children}</StoreContext.Provider>,
      });
      result.current(2);
      result.current(2);
      expect(attempts).toBe(1);
      await act(async () => first.done());
      expect(attempts).toBe(1);

      await act(async () => result.current(2));
      expect(attempts).toBe(2);
      await act(async () => result.current(2));
      expect(store.getState().chat.convs.c_general.read_seq).toBe(2);
    } finally {
      vi.restoreAllMocks();
    }
  });

  it("stale_channel an outstanding read neither marks the next account nor sends its queued followup", async () => {
    vi.spyOn(document, "hasFocus").mockReturnValue(true);
    try {
      const store = createAppStore();
      store.dispatch({ type: "chat_state", state: as("usr_a") });
      const { client } = fakeChat([]);
      const read = deferred<{ conv: string; read_seq: number; mentions: number }>();
      const reads: number[] = [];
      client.chatRead = (_conv, seq) => { reads.push(seq); return read.promise; };
      const { result } = renderHook(() => useReadMarker(client, { conv: "c_general" }), {
        wrapper: ({ children }) => <StoreContext.Provider value={store}>{children}</StoreContext.Provider>,
      });
      result.current(1);
      result.current(2);
      act(() => store.dispatch({ type: "chat_state", state: as("usr_b") }));
      await act(async () => read.done({ conv: "c_general", read_seq: 1, mentions: 0 }));
      expect(reads).toEqual([1]);
      expect(store.getState().chat.convs.c_general.read_seq).toBeUndefined();
    } finally {
      vi.restoreAllMocks();
    }
  });

  const pendingOf = (store: ReturnType<typeof createAppStore>) => store.getState().chat.open.c_general?.pending ?? [];
  const waiting: ChatPendingDTO = { client_id: "k1", conv: "c_general", root: null, text: "from a", state: "waiting" };
  const switchTo = (store: ReturnType<typeof createAppStore>, sub: string) => {
    act(() => store.dispatch({ type: "chat_state", state: as(sub) }));
    act(() => store.dispatch({ type: "chat_open", conv: "c_general" }));   // b's own window, as its screen opens it
  };

  function sender() {
    const store = createAppStore();
    const chat = { state: as("usr_a"), messages: { c_general: [] as ChatPostDTO[] }, threads: {}, pending: [] as ChatPendingDTO[], members: {}, people: [] };
    const daemon = new FakeDaemon({ chat });
    store.dispatch({ type: "chat_state", state: chat.state });
    return { store, chat, daemon, client: daemon.client() };
  }

  it("page_actor a same-org daemon switch cannot show another person's pages", async () => {
    const { store, chat, client } = sender();
    chat.state = as("usr_b");
    chat.messages.c_general.push(message(1, "private post"));
    Object.assign(chat.threads, { [threadKey("c_general", 1)]: [message(2, "private reply", { root: 1 })] });
    const { result } = renderHook(() => [useChatWindow(client, "c_general"), useChatWindow(client, "c_general", 1)],
      { wrapper: ({ children }) => <StoreContext.Provider value={store}>{children}</StoreContext.Provider> });
    await waitFor(() => expect(result.current.every((hold) => hold.failed)).toBe(true));
    expect(result.current.map((hold) => hold.window?.messages)).toEqual([[], []]);
  });

  it("brindle's own suggestion is hidden in the channel, while an agent's proposal still shows and a switch blocks it", async () => {
    const { store, chat, daemon, client } = sender();
    chat.messages.c_general.push(
      message(1, "Check inputs", { id: "c_general:1", kind: "suggestion", rule: { suggestion: "sg_1" } }),
      message(2, "Pin dependencies", { id: "c_general:2", kind: "suggestion", rule: { proposal: "wr_2", area: "learnings" } }),
    );
    render(<StoreContext.Provider value={store}><ChannelView client={client} conv="c_general" navigate={vi.fn()} /></StoreContext.Provider>);
    const [outside] = await screen.findAllByTestId("rule-suggestion");
    expect(outside.dataset.proposal).toBe("wr_2");
    expect(screen.getAllByTestId("rule-suggestion")).toHaveLength(1);
    chat.state = as("usr_b");
    await act(async () => { fireEvent.click(within(outside).getByRole("button", { name: "Not now" })); });
    expect(daemon.chatDecisions).toEqual([]);
    expect(outside.dataset.state).toBe("failed");
  });

  it("channel_account a stale channel cannot mute the new person's conversation or discard their reply", async () => {
    const { store, chat, client } = sender();
    const refused: ChatPendingDTO = { ...waiting, root: 1, state: "refused" };
    chat.pending = [refused];
    render(<StoreContext.Provider value={store}><ChannelView client={client} conv="c_general" thread={1} navigate={vi.fn()} /></StoreContext.Provider>);
    const panel = within(await screen.findByTestId("thread-panel"));
    const discard = await panel.findByRole("button", { name: "Discard" });
    chat.state = as("usr_b");
    const mute = screen.getByTestId("mute-toggle");
    await act(async () => {
      fireEvent.click(mute);
      fireEvent.click(discard);
    });
    expect(chat.state.conversations?.[0].muted).toBeFalsy();
    expect(chat.pending).toEqual([refused]);
    expect(within(screen.getByTestId("channel-header")).getByRole("alert")).toBeTruthy();
    expect(panel.getAllByRole("alert")).toHaveLength(2);
  });

  it("picker_account a mounted channel cannot list the next person's Library", async () => {
    const { store, chat, daemon, client } = sender();
    daemon.data.libraryDocs = [{ doc_id: "doc_a", title: "Private A" }];
    const preview = deferred<AnalysisDocDetail>();
    let requested = false;
    vi.spyOn(client, "doc").mockImplementation(() => { requested = true; return preview.promise; });
    render(<StoreContext.Provider value={store}><ChannelView client={client} conv="c_general" navigate={vi.fn()} /></StoreContext.Provider>);
    const add = await screen.findByRole("button", { name: "Add to message" });
    fireEvent.click(add);
    fireEvent.click(screen.getByRole("button", { name: "Link a Library document" }));
    await screen.findByRole("option", { name: /Private A/ });
    await waitFor(() => expect(requested).toBe(true));
    fireEvent.keyDown(screen.getByRole("combobox", { name: "Library document to link" }), { key: "Escape" });
    chat.state = as("usr_b");
    daemon.data.libraryDocs = [{ doc_id: "doc_b", title: "Private B" }];
    fireEvent.click(add);
    await act(async () => { fireEvent.click(screen.getByRole("button", { name: "Link a Library document" })); });
    const finder = screen.getByRole("dialog", { name: "Find a Library document" });
    await within(finder).findByRole("alert");
    await act(async () => { preview.done({ id: "doc_a", files: [{ name: "body", md: "Private preview" }], mentions: [], shared_with: [] }); });
    expect(within(finder).queryByRole("option", { name: /Private [AB]/ })).toBeNull();
    expect(within(finder).queryByText("Private preview")).toBeNull();
  });

  it("a leave answered after you opened another channel leaves you there", async () => {
    const store = createAppStore();
    const both = ["c_general", "c_other"].map((conv) => ({ conv, type: "channel", name: conv.slice(2), head: 0 }));
    const state = (conversations: typeof both): ChatStateDTO => ({ on: true, org: "org_a", me: { sub: "usr_me" }, conversations });
    store.dispatch({ type: "chat_state", state: state(both) });
    const left = deferred<{ members: [] }>();
    const client = { ...fakeChat([]).client, chatMembers: async () => ({ members: [] }), repos: async () => [],
      chatRemoveMember: () => left.promise } as unknown as DaemonClient;
    const navigate = vi.fn();
    const channel = (conv: string) => <StoreContext.Provider value={store}><ChannelView client={client} conv={conv} navigate={navigate} /></StoreContext.Provider>;
    const view = render(channel("c_general"));
    fireEvent.click(await screen.findByRole("button", { name: /#.*general/ }));
    fireEvent.click(screen.getByRole("button", { name: "Leave channel" }));
    fireEvent.click(screen.getByRole("button", { name: "Leave" }));
    view.rerender(channel("c_other"));
    act(() => store.dispatch({ type: "chat_state", state: state(both.slice(1)) }));   // the leave reaches the cache first
    expect(store.getState().chat.convs.c_general).toBeUndefined();
    await act(async () => { left.done({ members: [] }); await left.promise; });
    expect(navigate).not.toHaveBeenCalled();
  });

  it("draft_isolation a daemon switch before the UI prevents staging files and posting text", async () => {
    const { store, chat, daemon, client } = sender();
    const { result } = renderHook(() => useChatSend(client, "c_general"), {
      wrapper: ({ children }) => <StoreContext.Provider value={store}>{children}</StoreContext.Provider>,
    });
    chat.state = as("usr_b");
    const draft = { text: "from a", mentions: [], here: false, files: [] };
    await expect(result.current({ ...draft, files: [{ name: "a.txt", data_base64: "YQ==" }] })).rejects.toMatchObject({ code: "account_changed" });
    expect(daemon.chatStaged.size).toBe(0);
    await expect(result.current(draft)).rejects.toMatchObject({ code: "account_changed" });
    expect(chat.pending).toEqual([]);
  });

  it("draft_isolation a send answered after a direct switch puts no pending row in the next person's window", async () => {
    const store = createAppStore();
    store.dispatch({ type: "chat_state", state: as("usr_a") });
    const post = deferred<ChatPendingDTO>();
    const chatPost = vi.fn(() => post.promise);
    const { client } = fakeChat([]);
    render(<StoreContext.Provider value={store}><ChannelView client={{ ...client, chatPost } as unknown as DaemonClient} conv="c_general" navigate={vi.fn()} /></StoreContext.Provider>);
    const input = await box("Message #general");
    fireEvent.change(input, { target: { value: "from a" } });
    fireEvent.keyDown(input, { key: "Enter" });
    await waitFor(() => expect(chatPost).toHaveBeenCalled());

    act(() => store.dispatch({ type: "chat_state", state: as("usr_b") }));
    await box("Message #general");                                          // b's channel is open
    await act(async () => { post.done(waiting); await post.promise; });
    expect(pendingOf(store)).toEqual([]);
  });

  it.each([
    ["Message #general", "\ud800"],
    ["Reply", "😀".repeat(4096) + "a"],
  ])("rejects invalid text before staging a file in %s", async (placeholder, draft) => {
    const store = createAppStore();
    store.dispatch({ type: "chat_state", state: as("usr_a") });
    const { client } = fakeChat([message(1, "question", { replies: 1 })]);
    const chatUpload = vi.fn(async () => ({ file: "f1" }));
    const chatPost = vi.fn(async () => waiting);
    render(<StoreContext.Provider value={store}><ChannelView client={{ ...client, chatUpload, chatPost } as unknown as DaemonClient} conv="c_general" thread={1} navigate={vi.fn()} /></StoreContext.Provider>);
    const input = await box(placeholder);
    fireEvent.change(input, { target: { value: draft } });
    fireEvent.paste(input, { clipboardData: { getData: () => "", files: [new File(["a"], "a.txt")] } });
    await screen.findByTestId("attachment-chip");
    await act(async () => { fireEvent.keyDown(input, { key: "Enter" }); });
    expect(chatUpload).not.toHaveBeenCalled();
    expect(chatPost).not.toHaveBeenCalled();
    expect(screen.getByRole("alert")).toBeTruthy();
    expect(input.value).toBe(draft);
    expect(screen.getByTestId("attachment-chip")).toBeTruthy();

    fireEvent.change(input, { target: { value: "😀".repeat(4096) } });
    await act(async () => { fireEvent.keyDown(input, { key: "Enter" }); });
    expect(chatUpload).toHaveBeenCalledTimes(1);
    expect(chatPost).toHaveBeenCalledTimes(1);
    expect(screen.queryByTestId("attachment-chip")).toBeNull();
  });

  it.each(["direct switch", "rejoin", "rejoin during rejected POST"])("draft_isolation a send spanning a %s requires fresh files on resubmit", async (change) => {
    const store = createAppStore();
    store.dispatch({ type: "chat_state", state: as("usr_a") });
    const rejectPost = change === "rejoin during rejected POST";
    const resume = deferred<void>();
    let staged = 0;
    const chatUpload = async () => {
      const file = `f${++staged}`;
      if (!rejectPost && staged === 2) await resume.promise;
      return { file };
    };
    const posts: string[][] = [];
    let posting = false;
    const chatPost = async (_conv: string, body: { files: string[] }) => {
      if (rejectPost && !posting) {
        posting = true;
        await resume.promise;
        throw new DaemonError("not_a_member", "removed", 403);
      }
      posts.push(body.files);
      return waiting;
    };
    const { client: base } = fakeChat([]);
    render(<StoreContext.Provider value={store}><ChannelView client={{ ...base, chatUpload, chatPost } as unknown as DaemonClient} conv="c_general" navigate={vi.fn()} /></StoreContext.Provider>);
    const input = await box("Message #general");
    fireEvent.change(input, { target: { value: "keep me" } });
    fireEvent.change(screen.getByTestId("chat-file-picker"), { target: { files: ["a", "b", "c"].map((s) => new File([s], s + ".txt")) } });
    await waitFor(() => expect(screen.getAllByTestId("attachment-chip")).toHaveLength(3));
    fireEvent.keyDown(input, { key: "Enter" });
    await waitFor(() => expect(rejectPost ? posting : staged === 2).toBe(true));

    if (change === "direct switch") {
      act(() => store.dispatch({ type: "chat_state", state: as("usr_b") }));
      expect((await box("Message #general")).value).toBe("");
      expect(screen.queryAllByTestId("attachment-chip")).toHaveLength(0);
    } else {
      act(() => {
        store.dispatch({ type: "chat_state", state: { ...as("usr_a"), conversations: [] } });
        store.dispatch({ type: "chat_state", state: as("usr_a") });
      });
    }
    await act(async () => { resume.done(); await resume.promise; });
    expect(staged).toBe(rejectPost ? 3 : 2);
    expect(posts).toEqual([]);
    expect(pendingOf(store)).toEqual([]);

    if (change === "direct switch") act(() => store.dispatch({ type: "chat_state", state: as("usr_a") }));
    const restored = await box("Message #general");
    expect(restored.value).toBe("keep me");
    expect(screen.getAllByTestId("attachment-chip")).toHaveLength(3);
    await act(async () => { fireEvent.keyDown(restored, { key: "Enter" }); });
    expect(posts).toEqual([rejectPost ? ["f4", "f5", "f6"] : ["f3", "f4", "f5"]]);
  });

  it("draft_isolation connecting_switch an upload answered after A, connecting without me, then B posts nothing as B", async () => {
    const store = createAppStore();
    store.dispatch({ type: "chat_state", state: as("usr_a") });
    const upload = deferred<{ file: string }>();
    const chatUpload = vi.fn(() => upload.promise);
    const chatPost = vi.fn(async () => waiting);
    const { client: base } = fakeChat([]);
    render(<StoreContext.Provider value={store}><ChannelView client={{ ...base, chatUpload, chatPost } as unknown as DaemonClient} conv="c_general" navigate={vi.fn()} /></StoreContext.Provider>);
    const input = await box("Message #general");
    fireEvent.change(input, { target: { value: "a's text" } });
    fireEvent.change(screen.getByTestId("chat-file-picker"), { target: { files: [new File(["a"], "a.txt")] } });
    await waitFor(() => expect(screen.getAllByTestId("attachment-chip")).toHaveLength(1));
    fireEvent.keyDown(input, { key: "Enter" });
    await waitFor(() => expect(chatUpload).toHaveBeenCalled());

    // What the daemon answers between two people: same organization, chat on, no `me` yet.
    const gen = store.getState().chat.gen;
    act(() => store.dispatch({ type: "chat_state", state: { on: true, link: "connecting", org: "org_a" } }));
    expect(store.getState().chat.gen).toBe(gen + 1);
    act(() => store.dispatch({ type: "chat_state", state: as("usr_b") }));
    await box("Message #general");
    await act(async () => { upload.done({ file: "f1" }); await upload.promise; });
    expect(chatPost).not.toHaveBeenCalled();                                // a's text never goes out as b
    expect(pendingOf(store)).toEqual([]);
  });

  it("draft_isolation Send again and Discard answered after a direct switch leave the next person's window alone", async () => {
    const store = createAppStore();
    store.dispatch({ type: "chat_state", state: as("usr_a") });
    const again = deferred<ChatPendingDTO>();
    const discard = deferred<void>();
    const client = { chatSendAgain: vi.fn(() => again.promise), chatDiscard: vi.fn(() => discard.promise) } as unknown as DaemonClient;
    const refused: ChatPendingDTO = { ...waiting, state: "refused" };
    store.dispatch({ type: "chat_open", conv: "c_general" });
    store.dispatch({ type: "chat_pending", pending: refused });
    render(<StoreContext.Provider value={store}><PendingRow client={client} pending={refused} me="usr_a" /></StoreContext.Provider>);
    fireEvent.click(screen.getByRole("button", { name: "Send again" }));
    await waitFor(() => expect(client.chatSendAgain).toHaveBeenCalled());
    switchTo(store, "usr_b");
    await act(async () => { again.done({ ...waiting, state: "waiting" }); await again.promise; });
    expect(pendingOf(store)).toEqual([]);

    // Discard: b's window holds a row with the same key; a's late answer must not remove it.
    act(() => store.dispatch({ type: "chat_pending", pending: waiting }));
    fireEvent.click(screen.getByRole("button", { name: "Discard" }));
    await waitFor(() => expect(client.chatDiscard).toHaveBeenCalled());
    switchTo(store, "usr_a");
    switchTo(store, "usr_b");
    act(() => store.dispatch({ type: "chat_pending", pending: waiting }));
    await act(async () => { discard.done(); await discard.promise; });
    expect(pendingOf(store)).toHaveLength(1);
  });

  it("draft_isolation a direct switch of person drops the windows and pending rows and invalidates pages asked before it", () => {
    const store = createAppStore();
    store.dispatch({ type: "chat_state", state: as("usr_a") });
    store.dispatch({ type: "chat_open", conv: "c_general" });
    store.dispatch({ type: "chat_pending", pending: { conv: "c_general", client_id: "p1", text: "unsent", state: "waiting" } satisfies ChatPendingDTO });
    const before = store.getState().chat;
    expect(before.open.c_general?.pending).toHaveLength(1);

    store.dispatch({ type: "chat_state", state: as("usr_b") });
    const after = store.getState().chat;
    expect(after.open).toEqual({});
    expect(after.gen).toBe(before.gen + 1);

    store.dispatch({ type: "chat_open", conv: "c_general" });
    const page = { messages: [message(1, "from a's read")], pending: [], more: false };
    store.dispatch({ type: "chat_page", conv: "c_general", page, gen: before.gen, asked: 1, opened: store.getState().chat.opened });
    expect(store.getState().chat.open.c_general?.messages).toEqual([]);
  });
});

/* A log whose newest events are not messages (an edit): the daemon's `have` and `head` count events, the
   rows it returns are only the messages. The read marker has to follow the events, not the rows. */
describe("Chat kept_windows", () => {
  const state = (sub = "usr_me"): ChatStateDTO => ({ on: true, link: "live", org: "org_a", me: { sub, handle: sub },
    conversations: [{ conv: "c_general", type: "channel", name: "general", head: 1 }, { conv: "c_random", type: "channel", name: "random", head: 1 }] });

  it("shows a chat again at once, and reads nothing as read until it has been read again", async () => {
    vi.spyOn(document, "hasFocus").mockReturnValue(true);
    try {
      const { client } = fakeChat([message(1, "kept words")]);
      // The marker is never taken, so the conversation stays unread.
      const marked = vi.spyOn(client, "chatRead").mockRejectedValue(new Error("offline"));
      const store = createAppStore();
      store.dispatch({ type: "chat_state", state: state() });
      const view = (conv: string) => <StoreContext.Provider value={store}><ChannelView client={client} conv={conv} navigate={vi.fn()} /></StoreContext.Provider>;
      const { rerender } = render(view("c_general"));
      await screen.findByText("kept words");
      await waitFor(() => expect(marked).toHaveBeenCalled());
      rerender(view("c_random"));
      await screen.findByText("kept words");

      const held = deferred<ChatPageDTO>();
      vi.spyOn(client, "chatMessages").mockReturnValue(held.promise);
      marked.mockClear();
      rerender(view("c_general"));
      expect(screen.getByText("kept words")).toBeTruthy();
      expect(document.querySelector('[data-state="loading"]')).toBeNull();
      await act(async () => {});
      expect(marked).not.toHaveBeenCalled();
      await act(async () => held.done({ messages: [message(1, "kept words")], pending: [], more: false, head: 1, have: 1 }));
      await waitFor(() => expect(marked).toHaveBeenCalled());
    } finally {
      vi.restoreAllMocks();
    }
  });

  it("a kept thread stays unread through a stale answer, and a kept window hears of changes", () => {
    const store = createAppStore();
    store.dispatch({ type: "chat_state", state: state() });
    const open = () => store.dispatch({ type: "chat_open", conv: "c_general", root: 1 });
    const page = (stale: boolean) => {
      const { gen, threads } = store.getState().chat;
      store.dispatch({ type: "chat_page", conv: "c_general", root: 1, gen, asked: 0, through: 2, opened: threads[threadKey("c_general", 1)].opened,
        page: { messages: [message(2, "a reply", { root: 1 })], stale } });
    };
    open();
    page(false);
    store.dispatch({ type: "chat_open", conv: "c_general" });
    store.dispatch({ type: "chat_page", conv: "c_general", gen: store.getState().chat.gen, asked: 1, through: 1,
      opened: store.getState().chat.open.c_general.opened, page: { messages: [message(1, "root")] } });
    store.dispatch({ type: "chat_close", conv: "c_general" });
    store.dispatch({ type: "stream", message: { type: "event", id: 1, ts: 0, kind: "chat.changed", payload: { org: "org_a", what: "message", conv: "c_general", seq: 9 },
      repo_root: null, root_id: null, agent_id: null, workspace_id: null, task_id: null } });
    expect(store.getState().chat.kept.c_general.named).toBe(9);
    open();
    page(true);
    expect(store.getState().chat.threads[threadKey("c_general", 1)].restored).toBe(true);
    page(false);
    expect(store.getState().chat.threads[threadKey("c_general", 1)].restored).toBe(false);
  });

  it("shows a chat again at once when it was empty and has moved on since", async () => {
    const { client } = fakeChat([]);
    const store = createAppStore();
    const empty = state();
    empty.conversations![0].head = 0;
    store.dispatch({ type: "chat_state", state: empty });
    const view = (conv: string) => <StoreContext.Provider value={store}><ChannelView client={client} conv={conv} navigate={vi.fn()} /></StoreContext.Provider>;
    const { rerender } = render(view("c_general"));
    await waitFor(() => expect(document.querySelector('[data-state="empty"]')).not.toBeNull());
    rerender(view("c_random"));
    act(() => store.dispatch({ type: "chat_conv", conv: "c_general", row: { ...state().conversations![0], head: 3, behind: true } }));
    vi.spyOn(client, "chatMessages").mockReturnValue(deferred<ChatPageDTO>().promise);
    rerender(view("c_general"));
    expect(document.querySelector('[data-state="loading"]')).toBeNull();
  });

  it("refuses a people write made before events were lost that arrives after", () => {
    const store = createAppStore();
    store.dispatch({ type: "chat_state", state: state() });
    const { gen, swept } = store.getState().chat;
    store.dispatch({ type: "stream", message: { type: "resnapshot", reason: "events_lost" } });
    store.dispatch({ type: "chat_directory", conv: "c_general", gen, swept, membership: undefined, rows: new Map() });
    expect(store.getState().chat.directory).toEqual({});
  });

  it("drops people read before events were lost, and reads them again", async () => {
    const store = createAppStore();
    store.dispatch({ type: "chat_state", state: state() });
    const { client } = fakeChat([message(1, "hello")]);
    const old = deferred<{ people: ChatPrincipalDTO[] }>();
    let asked = 0;
    client.chatPeople = () => ++asked === 1 ? old.promise : Promise.resolve({ people: [{ kind: "person", sub: "u_maya", name: "Maya Now" }] });
    client.chatMembers = async () => ({ members: [] });
    render(<StoreContext.Provider value={store}><ChannelView client={client} conv="c_general" navigate={vi.fn()} /></StoreContext.Provider>);
    await screen.findByText("hello");
    await act(async () => { store.dispatch({ type: "stream", message: { type: "resnapshot", reason: "events_lost" } }); });
    await act(async () => old.done({ people: [{ kind: "person", sub: "u_maya", name: "Maya Before" }] }));
    await screen.findByText("Maya Now");
    expect(screen.queryByText("Maya Before")).toBeNull();
    expect(store.getState().chat.directory.c_general.rows.get("u_maya")?.name).toBe("Maya Now");
  });

  it.each([
    ["an account switch", { type: "chat_state", state: state("usr_b") }, []],
    ["a sign-out", { type: "account", account: { signed_in: false } }, []],
    ["lost events", { type: "stream", message: { type: "resnapshot", reason: "events_lost" } }, []],
    ["a lost membership", { type: "chat_conv", conv: "c_general", row: null }, ["c_random"]],
  ] as const)("keeps nothing it may no longer show after %s", async (_how, lost, left) => {
    const store = createAppStore();
    store.dispatch({ type: "chat_state", state: state() });
    const { client } = fakeChat([message(1, "private words")]);
    client.chatPeople = async () => ({ people: [{ kind: "person", sub: "u_maya", name: "Maya" }] });
    client.chatMembers = async () => ({ members: [] });
    const view = (conv: string) => <StoreContext.Provider value={store}><ChannelView client={client} conv={conv} navigate={vi.fn()} /></StoreContext.Provider>;
    const { rerender, unmount } = render(view("c_general"));
    await screen.findByText("Maya");
    rerender(view("c_random"));
    await screen.findByText("Maya");
    unmount();
    expect(Object.keys(store.getState().chat.kept)).toEqual(["c_general", "c_random"]);
    expect(Object.keys(store.getState().chat.directory)).toEqual(["c_general", "c_random"]);
    act(() => store.dispatch(lost as Parameters<typeof store.dispatch>[0]));
    expect(Object.keys(store.getState().chat.kept)).toEqual(left);
    expect(Object.keys(store.getState().chat.directory)).toEqual(left);
  });

  it("a reopened thread the engine refuses shows none of its saved replies, before any removal event", async () => {
    const store = createAppStore();
    store.dispatch({ type: "chat_state", state: state() });
    const { client } = fakeChat([message(1, "the question", { replies: 1 }), message(2, "private reply", { root: 1 })]);
    const view = <StoreContext.Provider value={store}><ChannelView client={client} conv="c_general" thread={1} navigate={vi.fn()} /></StoreContext.Provider>;
    const { unmount } = render(view);
    await screen.findByText("private reply");
    unmount();
    let refuse!: (error: unknown) => void;
    client.chatThread = () => new Promise((_, reject) => { refuse = reject; });
    client.chatMessages = () => new Promise(() => {});
    render(view);
    expect(screen.getByText("private reply")).toBeTruthy();       // kept, until the engine answers
    await act(async () => refuse(new DaemonError("not_a_member", "removed", 403)));
    expect(screen.queryByText("private reply")).toBeNull();
    const { kept, threads, open } = store.getState().chat;
    expect(Object.keys({ ...kept, ...threads, ...open })).toEqual([]);
  });
});

describe("Chat event_reads", () => {
  const open = (opts: { head: number; have: number; planTail?: boolean; thread?: number; at?: number; threadPage?: ChatPageDTO; channelPage?: Promise<ChatPageDTO>; refusal?: () => Promise<void> | undefined }) => {
    const focus = vi.spyOn(document, "hasFocus").mockReturnValue(true);
    const store = createAppStore();
    store.dispatch({ type: "chat_state", state: { on: true, link: "live", org: "org_a", me: { sub: "usr_me", handle: "me" },
      conversations: [{ conv: "c_general", type: "channel", name: "general", head: opts.head, read_seq: 0, unread: true }] } });
    const reads: { seq: number; root?: number }[] = [];
    const client = {
      docs: async () => ({ docs: [] }),
      chatChannelPlans: async () => ({ plans: [] }),
      chatMessages: async (): Promise<ChatPageDTO> => opts.channelPage ?? {
        messages: [message(1, "first", { replies: 1 })], pending: [], more: false, have: opts.have, head: opts.head, floor: 0,
      },
      chatThread: async (): Promise<ChatPageDTO> => opts.threadPage ?? { messages: [message(1, "its reply", { root: 1 })], pending: [], more: false, have: 2, head: 2 },
      chatRead: async (conv: string, seq: number, root?: number) => {
        const refusal = opts.refusal?.();
        if (refusal) {
          await refusal;
          throw new Error("Team chat is still connecting");
        }
        reads.push({ seq, root });
        return { conv, read_seq: seq, mentions: 0, ...(opts.planTail && { head: opts.head, unread: false }) };
      },
      onBus: () => () => {},
    } as unknown as DaemonClient;
    render(<StoreContext.Provider value={store}><ChannelView client={client} conv="c_general" thread={opts.thread} at={opts.at} navigate={vi.fn()} /></StoreContext.Provider>);
    return { store, reads, focus };
  };
  afterEach(() => vi.restoreAllMocks());

  it.each([undefined, 1])("missing target releases scrolling and reads in log with root %s", async (root) => {
    // The channel has exhausted history. The thread claims more but repeats the same page.
    const { store, reads, focus } = open({ head: 2, have: 2, thread: root, at: root ? 1 : 2,
      threadPage: { messages: [message(2, "its reply", { root: 1 })], more: true, have: 2, head: 2 } });
    focus.mockReturnValue(false);
    await act(async () => {});   // Flush the older page and the completion of the history walk.
    const row = screen.getByText(root ? "its reply" : "first", { selector: "p" });
    const list = row.closest<HTMLElement>('[role="log"]')!;
    Object.defineProperty(list, "scrollHeight", { value: 300, configurable: true });
    fireEvent.scroll(list, { target: { scrollTop: 300 } });
    fireEvent.scroll(list, { target: { scrollTop: 0 } });
    const chat = store.getState().chat;
    const w = root ? chat.threads[threadKey("c_general", root)] : chat.open.c_general;
    const arrive = (seq: number) => act(() => {
      store.dispatch({ type: "chat_page", conv: "c_general", root, gen: chat.gen, opened: w.opened, asked: seq,
        page: { messages: [message(seq, `next ${seq}`, { root })], have: seq, head: seq, more: false } });
    });
    focus.mockReturnValue(true);
    await act(async () => { window.dispatchEvent(new Event("focus")); });
    arrive(3);
    expect(list.scrollTop).toBe(0);
    // With the thread open the adjacent channel still has its own visible end.
    expect(reads.filter((r) => r.root === root)).toEqual([]);
    list.scrollTop = 300;
    await act(async () => { fireEvent.scroll(list); });
    expect(reads).toContainEqual({ seq: 3, root });
    Object.defineProperty(list, "scrollHeight", { value: 400, configurable: true });
    arrive(4);
    expect(list.scrollTop).toBe(400);
    // An image or emoji loads: the browser moves the offset itself, and says so before the new size is seen.
    Object.defineProperty(list, "scrollHeight", { value: 500 });
    fireEvent.scroll(list, { target: { scrollTop: 340 } });
    arrive(5);
    expect(list.scrollTop).toBe(500);
  });

  // The daemon refuses the read as the channel opens, then recovers and chat state is refreshed.
  it.each(["after", "before"])("read without a click: a read refused at opening is asked again when chat recovers %s the refusal arrives", async (recovers) => {
    const refusal = deferred<void>();
    let refusing = true;
    let refused = 0;
    const { store, reads } = open({ head: 2, have: 2, thread: 1, refusal: () => {
      if (!refusing) return undefined;
      refused++;
      return refusal.promise;
    } });
    await act(async () => {});
    expect(refused).toBe(2);   // the channel and the thread open beside it
    const { convs, ...chat } = store.getState().chat;
    const refresh = () => act(async () => {
      store.dispatch({ type: "chat_state", state: { on: true, link: "live", org: chat.org!, me: chat.me!, conversations: Object.values(convs) } });
    });
    if (recovers === "after") {
      await act(async () => refusal.done());
      expect(refused).toBe(2);   // not asked in a loop meanwhile
      refusing = false;
      await refresh();
    } else {
      refusing = false;
      await refresh();
      await act(async () => refusal.done());
    }
    expect(reads.map((r) => r.root).sort()).toEqual([1, undefined]);
    expect(convMark(store.getState().chat.convs.c_general).state).toBe("none");
    expect(store.getState().chat.threadReads[threadKey("c_general", 1)]).toBe(2);
  });

  it("keeps a channel read when only plan notices follow the acknowledged message", async () => {
    const { store } = open({ head: 3, have: 1, planTail: true });
    await waitFor(() => expect(store.getState().chat.convs.c_general.read_seq).toBe(1));
    expect(store.getState().chat.convs.c_general.unread).toBe(false);
  });

  it("event_reads message 1 then an edit at 2: opening the channel reads through 2 and clears unread", async () => {
    vi.spyOn(Date, "now").mockReturnValue(1_800_000_000_000);
    const { store, reads, focus } = open({ head: 2, have: 2 });
    await screen.findByText("first", { selector: "p" });
    await waitFor(() => expect(reads).toContainEqual({ seq: 2, root: undefined }));
    await waitFor(() => expect(store.getState().chat.convs.c_general.unread).toBe(false));

    const { gen, open: windows } = store.getState().chat;
    await act(async () => {
      store.dispatch({ type: "chat_page", conv: "c_general", gen, opened: windows.c_general.opened, asked: 3,
        page: { messages: [message(3, "arrived while open")], pending: [], have: 3, head: 3, more: false } });
    });
    expect(store.getState().chat.convs.c_general.read_seq).toBe(3);

    focus.mockReturnValue(false);
    await act(async () => {
      store.dispatch({ type: "chat_page", conv: "c_general", gen, opened: windows.c_general.opened, asked: 4,
        page: { messages: [message(4, "above the outbox")],
          pending: [{ client_id: "waiting", conv: "c_general", text: "not sent yet", state: "waiting" }],
          have: 4, head: 4, more: false } });
    });
    const log = screen.getByRole("log", { name: "Messages" });
    const last = screen.getByText("above the outbox").closest("[data-message-entry]")!;
    vi.spyOn(last, "getBoundingClientRect").mockReturnValue(new DOMRect(0, -160, 100, 40));
    Object.defineProperty(log, "scrollHeight", { value: 500 });
    Object.defineProperty(log, "clientHeight", { value: 100 });
    log.scrollTop = 400;
    focus.mockReturnValue(true);
    await act(async () => { window.dispatchEvent(new Event("focus")); });
    expect(store.getState().chat.convs.c_general.read_seq).toBe(4);
  });

  it("event_reads a log the daemon has not synced past 2 is read through 2 only, never through its head", async () => {
    const { reads } = open({ head: 5, have: 2 });
    await screen.findByText("first", { selector: "p" });
    await waitFor(() => expect(reads.length).toBeGreaterThan(0));
    expect(Math.max(...reads.map((r) => r.seq))).toBe(2);
  });

  it("event_reads a refresh across full pages while the cache grows marks only what it loaded", async () => {
    vi.spyOn(document, "hasFocus").mockReturnValue(true);
    const store = createAppStore();
    store.dispatch({ type: "chat_state", state: { on: true, link: "live", org: "org_a", me: { sub: "usr_me", handle: "me" },
      conversations: [{ conv: "c_general", type: "channel", name: "general", head: 1, read_seq: 0 }] } });
    const reads: number[] = [];
    let cached = 1;                                   // events the daemon holds; the log is all messages
    const client = {
      docs: async () => ({ docs: [] }),
      chatChannelPlans: async () => ({ plans: [] }),
      chatMessages: async (_conv: string, q: { after?: number; limit?: number } = {}): Promise<ChatPageDTO> => {
        const from = (q.after ?? 0) + 1;
        const to = Math.min(cached, from + (q.limit ?? 50) - 1);
        const rows = Array.from({ length: Math.max(0, to - from + 1) }, (_, i) => message(from + i, `m${from + i}`));
        const page = { messages: rows, pending: [], more: false, have: cached, head: cached, floor: 0 };
        if (from === 2) cached = 402;                  // more arrives between the first full page and the second
        return page;
      },
      chatRead: async (conv: string, seq: number) => { reads.push(seq); return { conv, read_seq: seq, mentions: 0 }; },
      onBus: () => () => {},
    } as unknown as DaemonClient;
    render(<StoreContext.Provider value={store}><ChannelView client={client} conv="c_general" navigate={vi.fn()} /></StoreContext.Provider>);
    await screen.findByText("m1");

    cached = 202;
    await act(async () => {
      store.dispatch({ type: "stream", message: { type: "event", id: 0, ts: 0, kind: "chat.changed", repo_root: null, root_id: null,
        agent_id: null, workspace_id: null, task_id: null, payload: { org: "org_a", what: "message", conv: "c_general", seq: 202 } } });
    });
    await waitFor(() => expect(store.getState().chat.open.c_general.newest).toBe(401));
    expect(store.getState().chat.open.c_general.watermark).toBe(401);   // not 402: that message was never loaded
    expect(Math.max(...reads)).toBeLessThanOrEqual(401);
  });

  it("event_reads a thread reads through its own newest event and stays at the end when the root arrives", async () => {
    const parent = deferred<ChatPageDTO>();
    const { reads } = open({ head: 2, have: 2, thread: 1, channelPage: parent.promise });
    await screen.findByText("its reply");
    await waitFor(() => expect(reads).toContainEqual({ seq: 2, root: 1 }));
    const log = within(screen.getByTestId("thread-panel")).getByRole("log", { name: "Replies" });
    Object.defineProperty(log, "scrollHeight", { configurable: true, value: 300 });
    log.scrollTop = 300;
    fireEvent.scroll(log);
    Object.defineProperty(log, "scrollHeight", { value: 500 });
    await act(async () => parent.done({ messages: [message(1, "first", { replies: 1 })], have: 2, head: 2 }));
    expect(within(log).getByText("first")).toBeTruthy();
    expect(log.scrollTop).toBe(500);
  });
});

describe("Chat bounded_window", () => {
  /** A channel window over a cache the test fills: `arrive` adds posts and says so, `served` counts rows read since. */
  async function burstWindow() {
    const store = createAppStore();
    store.dispatch({ type: "chat_state", state: { on: true, link: "live", org: "org_a", me: { sub: "usr_me", handle: "me" },
      conversations: [{ conv: "c_general", type: "channel", name: "general", head: 1, read_seq: 0 }] } });
    const rows: ChatPostDTO[] = [message(1, "m1")];
    let served = 0;                                   // rows the cache handed out since the last notification
    const client = {
      chatMessages: async (_conv: string, q: { before?: number; after?: number; limit?: number } = {}): Promise<ChatPageDTO> => {
        const kept = rows.filter((m) => m.seq < (q.before ?? Infinity) && m.seq > (q.after ?? 0));
        const shown = q.after !== undefined ? kept.slice(0, q.limit ?? 50) : kept.slice(-(q.limit ?? 50));
        served += shown.length;
        const head = rows[rows.length - 1].seq;
        return { messages: shown, pending: [], more: !!shown.length && shown[0].seq > rows[0].seq, have: head, head, floor: 0 };
      },
    } as unknown as DaemonClient;
    const { result } = renderHook(() => useChatWindow(client, "c_general"), {
      wrapper: ({ children }) => <StoreContext.Provider value={store}>{children}</StoreContext.Provider>,
    });
    // A quiet change names no seq: the window learns how far the cache reaches only from a read.
    const notify = async (quiet = false) => {
      served = 0;
      await act(async () => {
        store.dispatch({ type: "stream", message: { type: "event", id: 0, ts: 0, kind: "chat.changed", repo_root: null, root_id: null,
          agent_id: null, workspace_id: null, task_id: null,
          payload: { org: "org_a", what: "message", conv: "c_general", ...(quiet ? {} : { seq: rows[rows.length - 1].seq }) } } });
      });
    };
    const arrive = async (n: number, quiet = false) => {
      const from = rows[rows.length - 1].seq + 1;
      rows.push(...Array.from({ length: n }, (_, i) => message(from + i, `m${from + i}`)));
      await notify(quiet);
      await waitFor(() => expect(result.current.window?.newest).toBe(from + n - 1));
      await waitFor(() => expect(result.current.window?.stale).toBe(false));
      return from + n - 1;
    };
    await waitFor(() => expect(result.current.window?.newest).toBe(1));
    const shown = () => result.current.window!.messages.map((m) => m.seq);
    return { result, rows, notify, arrive, shown, served: () => served };
  }

  it("bounded_window a catch-up burst over many pages and notifications keeps the window and its reads bounded", async () => {
    const { result, rows, notify, arrive, shown, served } = await burstWindow();

    // The cache quietly fills with the whole history at once: the window shows its foot without reading all of
    // it, is read through to the foot, and keeps the rest a page away.
    let head = await arrive(3000, true);
    expect(served()).toBeLessThan(3000);
    expect(result.current.window!.watermark).toBe(head);
    expect(result.current.window!.more).toBe(true);

    // Then bursts of more than one page, a notification each: the window keeps only its newest rows.
    for (let i = 0; i < 4; i++) {
      head = await arrive(300);
      expect(served()).toBeLessThanOrEqual(WINDOW + 300);
      expect(result.current.window!.messages.length).toBeLessThanOrEqual(WINDOW);
    }
    expect(result.current.window!.watermark).toBe(head);
    // A change that names a seq that far past the window reads only its newest page.
    head = await arrive(3000);
    expect(served()).toBeLessThan(WINDOW);
    expect(result.current.window!.watermark).toBe(head);

    // After paging back, what the person was shown stays, and batch after batch only the live tail is held:
    // rows and rereads stay within what they asked for and a window of new rows.
    const before = result.current.window!.oldest;
    await act(async () => { result.current.older(); });
    await waitFor(() => expect(result.current.window!.oldest).toBeLessThan(before));
    const asked = result.current.window!.messages.length;
    const kept = result.current.window!.newest;
    for (let i = 0; i < 4; i++) {
      await arrive(300, true);
      expect(served()).toBeLessThanOrEqual(asked + WINDOW + 300);
      expect(result.current.window!.messages.length).toBeLessThanOrEqual(asked + WINDOW);
      expect(shown().filter((s) => s <= kept)).toHaveLength(asked);
    }
    // The rows between stay a click away.
    expect(shown()).not.toContain(kept + 1);
    await act(async () => { result.current.newer(); });
    await waitFor(() => expect(shown()).toContain(kept + 1));

    // A search target read in from far back survives a gap longer than a window, named or quiet, and still
    // takes an edit.
    const target = result.current.window!.oldest - 200;
    await act(async () => { await result.current.through(target); });
    expect(shown()).toContain(target);
    const history = shown().filter((s) => isHeld(result.current.window!, s)).length;
    head = await arrive(3000);
    expect(served()).toBeLessThan(history + WINDOW);
    head = await arrive(1000, true);
    expect(shown()).toContain(target);
    expect(shown()).toContain(head);
    rows[rows.findIndex((m) => m.seq === target)] = message(target, "edited");
    await notify();
    await waitFor(() => expect(result.current.window!.messages.find((m) => m.seq === target)?.text).toBe("edited"));
  });

  it("bounded_window a hit picked among rows already in the live tail survives trimming and a jump, and takes an edit", async () => {
    const { result, rows, notify, arrive, shown } = await burstWindow();
    await arrive(1000, true);
    const before = result.current.window!.oldest;
    await act(async () => { result.current.older(); });
    await waitFor(() => expect(result.current.window!.oldest).toBeLessThan(before));
    const asked = shown().length;
    const head = await arrive(300);
    const hit = head - 290;                          // among the oldest of the new rows, the first a trim drops
    await act(async () => { await result.current.through(hit); });
    await arrive(300);
    expect(shown()).toContain(hit);
    expect(shown()).not.toContain(hit + 1);          // the rows around it still go
    expect(shown().length).toBeLessThanOrEqual(asked + WINDOW + 1);
    // Filling the gap before the hit stops at it, so the gap after it still leads to a row picked there.
    await act(async () => { result.current.newer(); });
    await waitFor(() => expect(shown()).toContain(hit - 1));
    const missed = hit + 64;
    await act(async () => { await result.current.through(missed); });
    expect(shown()).toContain(missed);
    await arrive(3000);
    expect(shown()).toContain(hit);
    rows[rows.findIndex((m) => m.seq === hit)] = message(hit, "edited");
    await notify();
    await waitFor(() => expect(result.current.window!.messages.find((m) => m.seq === hit)?.text).toBe("edited"));
  });
});

const PEOPLE: ChatPrincipalDTO[] = [
  { kind: "person", sub: "u_maya", handle: "maya", name: "Maya" },
  { kind: "person", sub: "u_jon", handle: "jon", name: "Jon" },
  { kind: "person", sub: "u_ana", handle: "ana", name: "Ana" },
  { kind: "team", sub: "t_search", name: "Search", size: 1 },      // Ana's team
];
const channelRow = (conv: string, fields: Partial<ChatConvDTO> = {}): ChatConvDTO =>
  ({ conv, type: "channel", name: conv.slice(2), visibility: "open", state: "active", head: 0, read_seq: 0, version: 1, links: [], ...fields });

const place = (name: string) => document.querySelector<HTMLElement>(`[data-place="${name}"]`)!;

/** The sidebar, on Chat's list, and the conversation it opens, over the fake daemon (its chat routes as
    routes_chat.py answers). */
function chatApp(conversations: ChatConvDTO[] = [], extra: Partial<ConstructorParameters<typeof FakeDaemon>[0]> = {}) {
  const state: ChatStateDTO = { on: true, link: "live", org: "o_acme", me: { sub: "u_me", handle: "me" }, conversations };
  const daemon = new FakeDaemon({ repos: [{ repo_root: REPO, name: "proj" }], inbox: [], ...extra,
    chat: { state, messages: Object.fromEntries(conversations.map((c) => [c.conv, []])), threads: {}, pending: [], members: {}, people: PEOPLE,
      teams: { t_search: ["u_ana"] } } });
  const client = new DaemonClient({ baseUrl: BASE_URL, token: TOKEN, fetch: daemon.fetch });
  const { store, sync } = connectDaemon(daemon, client);
  store.dispatch({ type: "chat_state", state });
  client.chatOpenChannels = async () => ({ conversations: [] });
  function Shell() {
    const [route, setRoute] = useState<Route>({ screen: "channels" });
    return (
      <DirectPeopleProvider client={client}>
        <Sidebar route={route} navigate={setRoute} refresh={sync.refresh} />
        {route.screen === "chat" && <ChannelView client={client} conv={route.conv} navigate={setRoute} />}
        {route.screen === "channels" && <ChannelsPage client={client} navigate={setRoute} />}
        {route.screen === "settings" && <Notifications client={client} />}
      </DirectPeopleProvider>
    );
  }
  render(inTestContext(
    <AppUpdateProvider updates={{} as AppUpdates}><SessionsProvider client={client}><UsageProvider client={client}>
      <Shell />
    </UsageProvider></SessionsProvider></AppUpdateProvider>, { client, store }, { daemon: true, providers: true }));
  const created = () => daemon.requests.filter((r) => r.method === "POST" && r.path === "/chat/conversations").map((r) => r.body);
  return { daemon, client, store, created };
}

const sidebarRow = (conv: string) => waitFor(() => {
  const row = document.querySelector<HTMLElement>(`[data-testid="chat-groups"] button[data-conv="${conv}"]`);
  expect(row).toBeTruthy();
  return row!;
});

/* Choose someone in a PrincipalPicker (search, pick, Add). */
async function choose(picker: HTMLElement, sub: string, kind: "person" | "team" = "person") {
  const list = within(picker).getByRole("combobox");
  await waitFor(() => expect(list.querySelector(`option[value="${kind}:${sub}"]`)).toBeTruthy());
  fireEvent.change(list, { target: { value: `${kind}:${sub}` } });
  fireEvent.click(within(picker).getByRole("button", { name: "Add" }));
}

/* The sidebar's New message sheet, open, with Maya picked. */
async function newMessage() {
  fireEvent.click(await screen.findByRole("button", { name: "New message" }));
  const form = within(await screen.findByTestId("create-channel"));
  await choose(form.getByTestId("principal-picker"), "u_maya");
  return form;
}

describe("Chat screens", () => {
  it.each(["mention", "document"])("a lost response after a committed post preserves the %s across remounts", async (kind) => {
    const conv = "c_lost";
    const { client, daemon, store } = chatApp([channelRow(conv), channelRow("c_elsewhere")],
      { libraryDocs: [{ doc_id: "doc_plan", title: "Cache plan", kind: "plan" }] });
    fireEvent.click(await sidebarRow(conv));
    const box = (await screen.findByTestId("composer")).querySelector("textarea")!;
    const post = client.chatPost.bind(client);
    vi.spyOn(client, "chatPost").mockImplementationOnce(async (...args) => {
      await post(...args);
      throw new TypeError("connection lost");
    });
    if (kind === "document") {
      fireEvent.click(screen.getByRole("button", { name: "Add to message" }));
      fireEvent.click(screen.getByRole("button", { name: "Link a Library document" }));
      fireEvent.click(await screen.findByRole("option", { name: /Cache plan/ }));
    }
    const text = kind === "mention" ? "@maya see attached" : "see attached";
    fireEvent.change(box, { target: { value: text } });
    const file = new File(["a"], "a.txt");
    if (kind === "mention") {
      const input = screen.getByTestId("chat-file-picker");
      input.addEventListener("click", () => fireEvent.change(input, { target: { files: [file] } }), { once: true });
      fireEvent.click(screen.getByRole("button", { name: "Add to message" }));
      fireEvent.click(screen.getByRole("button", { name: "Attach files" }));
    } else {
      fireEvent.paste(box, { clipboardData: { getData: () => "", files: [file] } });
    }
    await screen.findByTestId("attachment-chip");
    await act(async () => { fireEvent.keyDown(box, { key: "Enter" }); });
    expect(box.value).toBe(text);
    expect(daemon.chatSent[0]).toMatchObject(kind === "mention"
      ? { mentions: [{ handle: "maya", sub: "u_maya" }] } : { library: "doc_plan" });
    expect(daemon.data.chat!.pending).toHaveLength(1);
    fireEvent.click(await sidebarRow("c_elsewhere"));
    expect(screen.queryByTestId("library-linked")).toBeNull();
    // Even after rejoining, an ambiguous POST must replay the committed payload.
    act(() => {
      store.dispatch({ type: "chat_conv", conv, row: null });
      store.dispatch({ type: "chat_conv", conv, row: channelRow(conv) });
    });
    const directory = deferred<Awaited<ReturnType<typeof client.chatPeople>>>();
    vi.spyOn(client, "chatPeople").mockImplementation(() => directory.promise);
    fireEvent.click(await sidebarRow(conv));
    const restored = (await screen.findByTestId("composer")).querySelector("textarea")!;
    if (kind === "document") expect(screen.getByTestId("library-linked").dataset.doc).toBe("doc_plan");
    // A later refusal says nothing about whether the first POST committed.
    vi.mocked(client.chatPost).mockRejectedValueOnce(new DaemonError("not_a_member", "removed", 403));
    await act(async () => { fireEvent.keyDown(restored, { key: "Enter" }); });
    expect(restored.value).toBe(text);
    await act(async () => { fireEvent.keyDown(restored, { key: "Enter" }); });
    expect(restored.value).toBe("");
    expect(daemon.chatSent[1]).toEqual(daemon.chatSent[0]);
    expect(screen.queryByTestId("library-linked")).toBeNull();
    expect(daemon.data.chat!.pending).toHaveLength(1);
    expect(daemon.chatStaged.size).toBe(1);
    expect(screen.getAllByTestId("pending-row")).toHaveLength(1);
  });

  it("a server without Team chat leaves no chat groups, Notifications tab or Team rules", async () => {
    const { store } = chatApp();
    const groups = () => document.querySelector('[data-testid="chat-groups"]');
    await waitFor(() => expect(groups()).toBeTruthy());
    act(() => store.dispatch({ type: "chat_state", state: { on: true, link: "unavailable", org: "o_acme" } }));
    expect(groups()).toBeNull();
    fireEvent.click(screen.getByTestId("profile-pill"));
    const rail = await screen.findByRole("tablist", { name: "Settings" });
    expect(within(rail).queryByRole("tab", { name: "Notifications" })).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "← Sessions" }));
    fireEvent.click(await screen.findByRole("button", { name: /^Library/ }));
    expect(await screen.findByRole("button", { name: /Drafting/ })).toBeTruthy();
    expect(screen.queryByRole("button", { name: /Team rules/ })).toBeNull();
  });

  it("an open channel left earlier is joined again from the Channels page and opens", async () => {
    const { daemon, client, store } = chatApp();
    const lunch = channelRow("c_lunch", { name: "lunch" });
    daemon.chatOpen = [lunch];
    delete (client as Partial<DaemonClient>).chatOpenChannels;            // chatApp's empty directory
    act(() => store.dispatch({ type: "chat_conv", conv: "c_lunch", row: null }));
    fireEvent.click(place("sessions"));       // the Channels page reads its directory as it opens
    fireEvent.click(place("chat"));
    fireEvent.click(await screen.findByRole("button", { name: "Join lunch" }));
    expect((await screen.findByTestId("channel-header")).textContent).toContain("lunch");
    expect(await sidebarRow("c_lunch")).toBeTruthy();
  });

  it("marks the opening unread boundary in the channel while its read marker advances", async () => {
    const conv = "c_search";
    const { daemon, store } = chatApp([channelRow(conv, { head: 3, read_seq: 1 }), channelRow("c_other")]);
    daemon.data.chat!.messages[conv] = [message(1, "already read"), message(2, "first unread", { replies: 1 }), message(3, "later unread")];
    daemon.data.chat!.threads[threadKey(conv, 2)] = [message(1, "thread reply", { root: 2 })];
    fireEvent.click(await sidebarRow(conv));
    const firstUnread = (await screen.findByText("first unread", { selector: "p" })).closest("[data-testid=message-row]")!;
    const divider = screen.getByRole("separator", { name: "New" });
    expect(divider.closest("[data-message-entry]")).toBe(firstUnread.closest("[data-message-entry]"));
    expect(divider.compareDocumentPosition(firstUnread) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    expect(firstUnread.querySelector("[data-avatar]")).toBeTruthy();

    act(() => {
      const row = store.getState().chat.convs[conv];
      store.dispatch({ type: "chat_conv", conv, row: { ...row, read_seq: 3, unread: false } });
    });
    expect(screen.getByRole("separator", { name: "New" })).toBe(divider);
    fireEvent.click(within(firstUnread as HTMLElement).getByTestId("reply-box"));
    const thread = within(await screen.findByTestId("thread-panel"));
    expect(thread.queryByRole("separator", { name: "New" })).toBeNull();

    fireEvent.click(await sidebarRow("c_other"));
    fireEvent.click(await sidebarRow(conv));
    await screen.findByText("first unread", { selector: "p" });
    expect(screen.queryByRole("separator", { name: "New" })).toBeNull();
  });

  it("rename keeps the displayed version across a chat_state refresh until confirmed", async () => {
    const conv = "c_search";
    const { daemon, store } = chatApp([channelRow(conv)]);
    fireEvent.click(await sidebarRow(conv));
    const header = within(await screen.findByTestId("channel-header"));
    const title = header.getByRole("button", { name: /#.*search/ });
    fireEvent.click(title);
    const rename = header.getByRole("button", { name: "Rename" });
    fireEvent.mouseDown(rename);
    act(() => { screen.getByRole("region", { name: "#search" }).focus(); });
    fireEvent.click(rename);
    const input = header.getByRole("textbox") as HTMLInputElement;
    fireEvent.change(input, { target: { value: "mine" } });
    const other = channelRow(conv, { name: "theirs", version: 2 });
    const state = daemon.data.chat!.state;
    state.conversations = [other];
    act(() => store.dispatch({ type: "chat_state", state }));
    await act(async () => { fireEvent.click(header.getByText("Rename")); });
    expect(other.name).toBe("theirs");
    expect(header.getByRole("alert").dataset.state).toBe("conflict");
    expect(header.getByRole("textbox")).toBe(input);
    expect(input.value).toBe("mine");
    await act(async () => { fireEvent.click(header.getByText("Rename")); });
    expect(other.name).toBe("mine");
    expect(header.queryByRole("textbox")).toBeNull();

    fireEvent.click(header.getByRole("button", { name: /#.*mine/ }));
    fireEvent.click(header.getByRole("button", { name: "Edit description" }));
    const topic = "Search indexing and queries";
    fireEvent.change(header.getByRole("textbox"), { target: { value: topic } });
    await act(async () => { fireEvent.click(header.getByRole("button", { name: "Save description" })); });
    expect(other.topic).toBe(topic);
    expect(header.queryByText(topic)).toBeNull();
    fireEvent.click(header.getByRole("button", { name: /#.*mine/ }));
    const description = header.getByTestId("channel-description");
    expect(description.textContent).toBe(topic);
    expect(description.parentElement?.firstElementChild).toBe(description);
  });

  it("rename cannot start without a version, and the company channel offers none, nor leaving", async () => {
    const conv = "c_unversioned";
    const { store } = chatApp([channelRow(conv)]);
    fireEvent.click(await sidebarRow(conv));
    const header = within(await screen.findByTestId("channel-header"));
    act(() => store.dispatch({ type: "chat_conv", conv, row: channelRow(conv, { version: undefined }) }));
    fireEvent.click(header.getByRole("button", { name: /#/ }));
    fireEvent.click(header.getByRole("button", { name: "Rename" }));
    expect(header.queryByRole("textbox")).toBeNull();
    act(() => store.dispatch({ type: "chat_conv", conv, row: channelRow(conv, { company: true }) }));
    expect(header.queryByText("Rename")).toBeNull();
    expect(header.queryByText("Leave channel")).toBeNull();
  });

  it.each(["keep", "discard", "resend"])("keeps the refreshed outbox state across late POST responses (%s)", async (action) => {
    const conv = "c_search";
    const { client, daemon } = chatApp([channelRow(conv, { name: "search" })]);
    fireEvent.click(await sidebarRow(conv));
    const box = (await screen.findByTestId("composer")).querySelector("textarea")!;
    const posted = deferred<Awaited<ReturnType<typeof client.chatPost>>>();
    const release = deferred<void>();
    const post = client.chatPost.bind(client);
    vi.spyOn(client, "chatPost").mockImplementationOnce(async (...args) => {
      const pending = await post(...args);
      posted.done(pending);
      await release.promise;
      return pending;
    });
    fireEvent.change(box, { target: { value: "First message" } });
    fireEvent.keyDown(box, { key: "Enter" });
    const pending = await posted.promise;
    const refuse = async (code: string) => {
      daemon.data.chat!.pending = [{ ...pending, state: "refused", code }];
      act(() => { daemon.publish("chat.changed", { payload: { org: "o_acme", what: "pending", conv, client_id: pending.client_id } }); });
      await waitFor(() => expect(screen.getByTestId("pending-row").textContent).toContain(code));
    };
    await refuse("not_member");
    if (action === "discard") {
      fireEvent.click(screen.getByRole("button", { name: "Discard" }));
      await waitFor(() => expect(screen.queryByTestId("pending-row")).toBeNull());
    } else if (action === "resend") {
      const resent = deferred<void>();
      const again = deferred<void>();
      const resend = client.chatSendAgain.bind(client);
      vi.spyOn(client, "chatSendAgain").mockImplementationOnce(async (...args) => {
        const response = await resend(...args);
        resent.done();
        await again.promise;
        return response;
      });
      fireEvent.click(screen.getByRole("button", { name: "Send again" }));
      await resent.promise;
      await refuse("forbidden");
      await act(async () => { again.done(); });
      expect(screen.getByTestId("pending-row").dataset.state).toBe("refused");
    }
    await act(async () => { release.done(); });
    if (action === "discard") {
      expect(screen.queryByTestId("pending-row")).toBeNull();
      return;
    }
    const row = screen.getByTestId("pending-row");
    expect(row.dataset.state).toBe("refused");
    expect(within(row).getAllByRole("button")).toHaveLength(2);
  });

  it("recovers refused edits and deletes from the outbox on refresh", async () => {
    const conv = "c_search";
    const { daemon } = chatApp([channelRow(conv, { name: "search", head: 42 })]);
    const chat = daemon.data.chat!;
    chat.messages[conv].push(message(41, "original"), message(42, "obsolete note"));
    chat.pending.push(
      { conv: "c_other", client_id: "change41", text: "another edit", state: "refused" },
      { conv: "c_other", client_id: "remove42", text: "another deletion", state: "refused" },
      { conv, client_id: "change41", operation: "edit", seq: 41, text: "corrected note", state: "refused" },
      { conv, client_id: "remove42", operation: "delete", seq: 42, text: "", state: "refused" },
    );
    fireEvent.click(await sidebarRow(conv));
    const [edit, deletion] = await screen.findAllByTestId("pending-row");
    expect(edit.textContent).toMatch(/edit.*#41/i);
    expect(edit.textContent).toContain("corrected note");
    expect(deletion.textContent).toMatch(/delete.*#42/i);
    expect(deletion.textContent).toContain("obsolete note");

    fireEvent.click(within(edit).getByRole("button", { name: "Send again" }));
    await waitFor(() => expect(edit.dataset.state).toBe("waiting"));
    fireEvent.click(within(deletion).getByRole("button", { name: "Discard" }));
    await waitFor(() => expect(screen.getAllByTestId("pending-row")).toHaveLength(1));
    expect(chat.pending).toMatchObject([
      { conv: "c_other", client_id: "change41", state: "refused" },
      { conv: "c_other", client_id: "remove42", state: "refused" },
      { conv, client_id: "change41", state: "waiting" },
    ]);
    expect(screen.getByText("obsolete note")).toBeTruthy();
  });

  it("shows linked repositories and roster in the channel header and lets the signed-in person leave", async () => {
    const { client, daemon, store } = chatApp([channelRow("c_search", { name: "search", topic: "Index and ranking", links: [
      { address: "github.com/acme-search/search" }, { address: "github.com/acme-search/search-ui" }] })]);
    daemon.data.chat!.members.c_search = [
      { kind: "person", sub: "u_me", handle: "me", member: true },
      { kind: "person", sub: "u_maya", handle: "maya", member: true },
      { kind: "person", sub: "u_jon", handle: "jon", member: false },
      { kind: "person", sub: "brindle", handle: "brindle", member: true, ai: true },
    ];
    daemon.data.chat!.state.features = ["brindle"];
    act(() => store.dispatch({ type: "chat_state", state: daemon.data.chat!.state }));
    fireEvent.click(await sidebarRow("c_search"));
    const header = await screen.findByTestId("channel-header");
    const actions = within(header);
    expect(actions.queryByTestId("channel-description")).toBeNull();
    const links = "github.com/acme-search · search, search-ui";
    expect(actions.queryByText(links)).toBeNull();
    fireEvent.click(actions.getByRole("button", { name: /#.*search/ }));
    expect(actions.getByTestId("channel-description").textContent).toBe("Index and ranking");
    expect(actions.getByText(links)).toBeTruthy();
    fireEvent.keyDown(document, { key: "Escape" });
    const roster = await actions.findByRole("button", { name: /^2\b.*members$/i });
    fireEvent.click(roster);
    const sheet = within(await screen.findByTestId("members"));
    await sheet.findByTestId("ai-badge");
    expect(sheet.getByRole("heading", { name: roster.textContent! })).toBeTruthy();
    fireEvent.click(sheet.getByRole("button", { name: "Close sheet" }));
    fireEvent.click(actions.getByRole("button", { name: /#.*search/ }));
    const removing = vi.spyOn(client, "chatRemoveMember").mockRejectedValueOnce(new Error("unreachable"));
    fireEvent.click(actions.getByRole("button", { name: "Leave channel" }));
    expect(removing).not.toHaveBeenCalled();                   // asks first
    // A leave that fails says so and can be tried again.
    await act(async () => { fireEvent.click(actions.getByRole("button", { name: "Leave" })); });
    expect(actions.getByRole("alert")).toBeTruthy();
    expect(store.getState().chat.convs.c_search).toBeTruthy();
    await act(async () => { fireEvent.click(actions.getByRole("button", { name: "Leave" })); });
    expect(store.getState().chat.convs.c_search).toBeUndefined();
    expect(screen.queryByTestId("channel-view")).toBeNull();
  });

  it("removed_creation ignores a new conversation lost before its creation answers", async () => {
    const { daemon, client, store } = chatApp();
    const create = deferred<ChatConvDTO>();
    client.chatCreate = () => create.promise;
    const form = await newMessage();
    fireEvent.click(form.getByRole("button", { name: "Start" }));
    const conv = "d_maya";
    await act(async () => {
      daemon.publish("chat.changed", { payload: { org: "o_acme", what: "conv", conv, removed: true } });
      store.dispatch({ type: "chat_state", state: await client.chatState() });
    });
    expect(store.getState().chat.removed.get("o_acme")?.has(conv)).toBe(true);
    await act(async () => create.done(channelRow(conv, { type: "dm" })));
    expect(store.getState().chat.convs[conv]).toBeUndefined();
    expect(screen.queryByTestId("channel-view")).toBeNull();
  });

  it.each(["rejoin", "refresh"])("removed_creation late_dm person card DM preserves state after a %s", async (change) => {
    const store = createAppStore();
    const dm = channelRow("d_maya", { type: "dm", head: 8, read_seq: 8, unread: false, mentions: 0 });
    const state = { on: true, org: "o_acme", me: { sub: "u_me" }, conversations: [dm] };
    store.dispatch({ type: "chat_state", state });
    const { client } = fakeChat([]);
    const create = deferred<ChatConvDTO>();
    client.chatCreate = () => create.promise;
    const routes: Route[] = [];
    const card = render(<StoreContext.Provider value={store}><PersonCard client={client} navigate={(route) => routes.push(route)}
      sub="u_maya" name="Maya" anchor={document.body} onClose={() => {}} /></StoreContext.Provider>);
    const button = screen.getByRole("button", { name: "Message" });
    fireEvent.click(button);
    const updated = { ...dm, head: 9, unread: true, mentions: 1 };
    if (change === "refresh") {
      card.unmount();
      act(() => store.dispatch({ type: "chat_state", state: { ...state, conversations: [updated] } }));
    } else {
      act(() => {
        store.dispatch({ type: "chat_conv", conv: dm.conv, row: null });
        store.dispatch({ type: "chat_conv", conv: dm.conv, row: updated });
      });
    }
    await act(async () => create.done(dm));
    expect(store.getState().chat.convs[dm.conv]).toMatchObject(updated);
    expect(routes).toEqual([]);
    if (change === "rejoin") expect(button.hasAttribute("disabled")).toBe(false);
  });

  it.each(["new", "existing"])("late_dm a dismissed %s DM keeps the latest sidebar state and replacement draft", async (kind) => {
    const dm = channelRow("c_maya", { type: "dm", head: 8, read_seq: 8, unread: false, mentions: 0 });
    const { client, store, daemon } = chatApp(kind === "existing" ? [dm] : []);
    const create = deferred<ChatConvDTO>();
    client.chatCreate = () => create.promise;
    const form = await newMessage();
    fireEvent.click(form.getByRole("button", { name: "Start" }));
    fireEvent.click(form.getByRole("button", { name: "Cancel" }));

    fireEvent.click(screen.getByRole("button", { name: "Find or create a channel" }));
    const draft = () => within(screen.getByRole("region", { name: "Channels" })).getByRole<HTMLInputElement>("textbox");
    fireEvent.change(draft(), { target: { value: "New project" } });
    const latest = kind === "existing" ? { ...dm, head: 9, unread: true, mentions: 1 } : dm;
    if (kind === "existing") {
      act(() => store.dispatch({ type: "chat_state", state: { ...daemon.data.chat!.state, conversations: [latest] } }));
    }
    await act(async () => create.done(dm));
    expect(store.getState().chat.convs[dm.conv]).toMatchObject(latest);
    await sidebarRow("c_maya");
    expect(draft().value).toBe("New project");
    expect(screen.queryByTestId("channel-view")).toBeNull();
  });

  it("c1 the create control makes a private channel and Members adds a person and a team to it", async () => {
    const { daemon, created } = chatApp();
    fireEvent.click(await screen.findByRole("button", { name: "Find or create a channel" }));
    const page = within(screen.getByRole("region", { name: "Channels" }));
    fireEvent.change(page.getByRole("textbox"), { target: { value: "Search Infra" } });
    fireEvent.click(await page.findByRole("button", { name: "Create private channel" }));
    await screen.findByTestId("channel-header");
    expect(created()).toEqual([{ type: "channel", name: "search-infra", visibility: "private" }]);

    // Any member adds a person from Members in the header; the list shows them.
    fireEvent.click(within(screen.getByTestId("channel-header")).getByRole("button", { name: /members?$/i }));
    const sheet = await screen.findByTestId("members");
    await choose(within(sheet).getByTestId("principal-picker"), "u_jon");
    fireEvent.click(within(sheet).getByRole("button", { name: "Add 1 to the channel" }));
    await waitFor(() => expect(within(within(sheet).getByRole("list", { name: "Members" })).getByText("Jon")).toBeTruthy());

    // A team, from the organization's teams the picker lists: its people join.
    await choose(within(sheet).getByTestId("principal-picker"), "t_search", "team");
    fireEvent.click(within(sheet).getByRole("button", { name: "Add 1 to the channel" }));
    await waitFor(() => expect(within(within(sheet).getByRole("list", { name: "Members" })).getByText("Ana")).toBeTruthy());
    expect(daemon.requests.filter((r) => r.method === "POST" && r.path === "/chat/conversations/c_search-infra/members").map((r) => r.body))
      .toEqual([{ add: [{ kind: "person", id: "u_jon" }] }, { add: [{ kind: "team", id: "t_search" }] }]);
  });

  it("c1 a direct conversation becomes a group conversation when a third person is added from Members", async () => {
    const { created } = chatApp();
    fireEvent.click((await newMessage()).getByRole("button", { name: "Start" }));
    const header = await screen.findByTestId("channel-header");
    const direct = screen.getByTestId("channel-view").querySelector("section")!.getAttribute("aria-label");

    // Its people are fixed: adding Jon starts the conversation of all three, which opens.
    fireEvent.click(within(header).getByRole("button", { name: "Members" }));
    const sheet = await screen.findByTestId("members");
    await choose(within(sheet).getByTestId("principal-picker"), "u_jon");
    fireEvent.click(within(sheet).getByRole("button", { name: "Start a group with them" }));
    await waitFor(() => expect(screen.queryByTestId("members")).toBeNull());
    expect(created().at(-1)).toEqual({ type: "dm", members: [
      { kind: "person", id: "u_me" }, { kind: "person", id: "u_maya" }, { kind: "person", id: "u_jon" }] });
    const rows = within(screen.getByRole("list", { name: "Direct messages" })).getAllByRole("button");
    expect(rows).toHaveLength(2);
    expect(rows.find((r) => r.getAttribute("aria-current") === "page")?.dataset.conv).not.toBe(direct);
  });

  it("cannot submit an old dialog after an org switch, even before React closes it", async () => {
    const { store, created } = chatApp();
    const form = await newMessage();
    const start = form.getByRole("button", { name: "Start" });
    await act(async () => {
      store.dispatch({ type: "chat_state", state: { on: true, org: "o_other", me: { sub: "u_me" }, conversations: [] } });
      fireEvent.click(start);
    });
    expect(created()).toEqual([]);
    expect(start.isConnected).toBe(false);
  });

  it("drops the open new message and its pending creation when the person changes", async () => {
    const { daemon, store, created } = chatApp();
    const form = await newMessage();
    const start = form.getByRole("button", { name: "Start" });
    // Switch after the POST starts, before the client can consume its response.
    await act(async () => {
      fireEvent.click(start);
      store.dispatch({ type: "chat_state", state: { on: true, org: "o_acme", me: { sub: "u_next" }, conversations: [] } });
    });
    expect(created()).toHaveLength(1);
    expect(daemon.requests.find((r) => r.method === "POST" && r.path === "/chat/conversations")?.query).toEqual({ expected_org: "o_acme", expected_sub: "u_me" });
    expect(store.getState().chat.order).toEqual([]);
    expect(screen.queryByTestId("channel-view")).toBeNull();
    expect(start.isConnected).toBe(false);
  });

  it("c1 the search bar's channel, sender, date and thread filters narrow what it finds (UC-15)", async () => {
    const { daemon } = chatApp([channelRow("c_search", { name: "search", head: 2 }),
      { conv: "c_dm", type: "dm", name: "", head: 1, read_seq: 0, version: 1, muted: true }]);
    daemon.data.chat!.members.c_dm = [{ sub: "u_me", name: "Viewer" }, { sub: "u_maya", name: "Maya Chen" }];
    const now = Math.floor(Date.now() / 1000);
    const said = (seq: number, text: string, sub: string, at: number, extra: Partial<ChatPostDTO> = {}): ChatPostDTO =>
      ({ id: `m${seq}`, seq, at, by: { kind: "person", sub, handle: sub.slice(2) }, text, kind: "message", ...extra });
    daemon.data.chat!.messages.c_search.push(said(1, "warm cache", "u_maya", now - 60),
      said(2, "warm oven", "u_jon", now - 3 * 86400), said(3, "warm reply", "u_jon", now - 30, { root: 1 }));
    daemon.data.chat!.messages.c_dm.push(said(1, "warm hello", "u_maya", now - 60));
    fireEvent.click(await sidebarRow("c_search"));
    const bar = await screen.findByTestId("search-bar");
    fireEvent.change(within(bar).getByLabelText("Search messages"), { target: { value: "warm" } });
    const found = async (texts: string[]) => waitFor(() =>
      expect(screen.queryAllByRole("listitem").flatMap((li) => li.textContent?.match(/warm \w+/)?.[0] ?? [])).toEqual(texts));
    await found(["warm cache", "warm oven", "warm reply"]);

    const direct = await sidebarRow("c_dm");
    await within(direct).findByText("Maya Chen");
    // The filters sit in one row behind the Filters button; each menu's pick is one click.
    fireEvent.click(within(bar).getByRole("button", { name: "Filters" }));
    const pickFrom = async (chip: RegExp, option: RegExp | string) => {
      fireEvent.click(screen.getByRole("button", { name: chip }));
      fireEvent.click(await screen.findByRole("menuitemradio", { name: option }));
    };

    await pickFrom(/^Threads:/, "Messages only");
    await found(["warm cache", "warm oven"]);
    await pickFrom(/^When:/, "Past day");
    await found(["warm cache"]);
    await pickFrom(/^From:/, /jon/i);
    await found([]);
    await pickFrom(/^From:/, /maya/i);
    await pickFrom(/^Where:/, "Maya Chen");
    await found(["warm hello"]);
    fireEvent.click(direct);
    expect(within(await screen.findByTestId("channel-header")).getByText("Maya Chen")).toBeTruthy();
    expect(screen.getByPlaceholderText("Message Maya Chen")).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Settings" }));
    expect(within(await screen.findByTestId("notify-mute")).getByText("Maya Chen")).toBeTruthy();
  });

  it.each([1280, 760])("c1 the rail opens the Library, and picking Chat from it goes back with Chat's list, not the page's own, at %s wide", async (width) => {
    vi.stubGlobal("innerWidth", width);
    chatApp([channelRow("c_search", { name: "search" })]);
    await sidebarRow("c_search");
    fireEvent.click(place("sessions"));
    const panel = screen.getByTestId("side-panel");
    expect(panel.dataset.panel).toBe("sessions");
    const library = screen.getByTestId("library-button");
    fireEvent.click(library);
    await waitFor(() => expect(library.getAttribute("aria-pressed")).toBe("true"));
    expect(panel.dataset.panel).toBeUndefined();
    expect(place("sessions").getAttribute("aria-expanded")).toBe("false");
    fireEvent.click(place("chat"));
    await waitFor(() => expect(library.getAttribute("aria-pressed")).toBe("false"));
    expect(panel.dataset.panel).toBe("chat");
    expect(place("chat").dataset.on).toBe("true");
    // Shown there and then: a narrow window opens it over the page.
    expect(place("chat").getAttribute("aria-expanded")).toBe("true");
    expect(panel.dataset.peek).toBe(width < 860 ? "open" : "closed");
  });

  it("c1 a list is an overlay that Escape closes only while the window is narrow", async () => {
    chatApp([channelRow("c_search", { name: "search" })]);
    await sidebarRow("c_search");
    const panel = screen.getByTestId("side-panel");
    // Whether Escape gets past the sidebar to the page under it.
    const escapes = () => fireEvent.keyDown(document.body, { key: "Escape" });
    const resize = (width: number) => act(() => { vi.stubGlobal("innerWidth", width); window.dispatchEvent(new Event("resize")); });
    const expanded = () => (["chat", "sessions"] as const).filter((name) => place(name).getAttribute("aria-expanded") === "true");

    // Beside the page there is nothing to close.
    fireEvent.click(place("sessions"));
    expect(expanded()).toEqual(["sessions"]);
    expect(escapes()).toBe(true);
    // Narrowed: the list goes, and opens over the page only when asked for.
    resize(760);
    expect(panel.dataset.peek).toBe("closed");
    expect(expanded()).toEqual([]);
    fireEvent.click(place("sessions"));
    expect(expanded()).toEqual(["sessions"]);
    expect(escapes()).toBe(false);
    expect(expanded()).toEqual([]);
    expect(document.activeElement).toBe(place("sessions"));
    // Widened with it open: beside the page again, and Escape is the page's.
    fireEvent.click(place("sessions"));
    resize(1280);
    expect(expanded()).toEqual(["sessions"]);
    expect(escapes()).toBe(true);
    resize(760);
    expect(expanded()).toEqual([]);
  });

  it("c1 shows message times, grows the composer, confirms deletion in place and opens the settings rail", async () => {
    const { daemon } = chatApp([channelRow("c_search", { name: "search", head: 1 })]);
    daemon.data.chat!.messages.c_search.push({ id: "c_search:1", seq: 1, at: Date.now() / 1000 - 4 * 60 - 5,
      by: { kind: "person", sub: "u_me", handle: "me" }, kind: "message",
      text: "the cache is warm **@me** [@jon.](https://example.org/@me) @me-other @unknown https://example.org/@me",
      mentions: [{ handle: "me", sub: "u_me" }, { handle: "jon.", sub: "u_jon" }] });
    const confirm = vi.spyOn(window, "confirm");
    fireEvent.click(await sidebarRow("c_search"));
    const row = await screen.findByTestId("message-row");
    const time = row.querySelector("time")!;
    expect(time.textContent).toBe(new Date(time.dateTime).toLocaleTimeString(undefined, { hour: "numeric", minute: "2-digit" }));
    expect(time.title).toBeTruthy();
    expect(row.querySelector('strong [data-mention="you"]')?.textContent).toBe("@me");
    expect(row.querySelector('[title="https://example.org/@me"] [data-mention="person"]')?.textContent).toBe("@jon.");
    expect(row.querySelectorAll("[data-mention]")).toHaveLength(2);

    // The message box grows with its text.
    const box = screen.getByTestId("composer").querySelector("textarea")!;
    // Measured while the box around it keeps its height, or WebKit scrolls the list beside it off its foot.
    const frame = screen.getByTestId("chat-composer");
    Object.defineProperty(frame, "offsetHeight", { configurable: true, value: 40 });
    Object.defineProperty(box, "scrollHeight", { configurable: true, get: () => box.style.height === "auto" && frame.style.height !== "40px" ? 0 : 96 });
    fireEvent.change(box, { target: { value: "one\ntwo\nthree\nfour" } });
    expect(box.style.height).toBe("96px");
    expect(frame.style.height).toBe("");

    // Delete asks in the row itself, never in a dialog.
    fireEvent.click(within(row).getByRole("button", { name: "Delete" }));
    expect(row.querySelector('[data-state="confirm-delete"]')).toBeTruthy();
    expect(document.activeElement).toBe(within(row).getByRole("button", { name: "Keep" }));
    expect(screen.queryByRole("dialog")).toBeNull();
    fireEvent.click(within(row).getByRole("button", { name: "Delete" }));
    await waitFor(() => expect(daemon.requests.some((r) => r.method === "DELETE" && r.path === "/chat/conversations/c_search/messages/1")).toBe(true));
    expect(confirm).not.toHaveBeenCalled();

    // Team chat's settings are pages of the vertical settings rail, not tabs across a page.
    fireEvent.click(screen.getByTestId("profile-pill"));
    const rail = await screen.findByRole("tablist", { name: "Settings" });
    expect(rail.getAttribute("aria-orientation")).toBe("vertical");
    fireEvent.click(within(rail).getByRole("tab", { name: "Notifications" }));
    await waitFor(() => expect(within(screen.getByRole("tablist", { name: "Settings" })).getByRole("tab", { name: "Notifications" }).getAttribute("aria-selected")).toBe("true"));
    expect(screen.getAllByRole("tablist").every((t) => t.getAttribute("aria-orientation") === "vertical")).toBe(true);

    // A failed action is said on a status line in the message's own row.
    cleanup();
    const failing = () => Promise.reject(new Error("the server is unreachable"));
    render(<MessageRow message={{ seq: 2, at: Date.now() / 1000, by: { kind: "person", sub: "u_me", handle: "me2" }, text: "mine", kind: "message" }}
      me="u_me" onDelete={failing} client={{} as DaemonClient} navigate={vi.fn()} />);
    const own = screen.getByTestId("message-row");
    expect(own.querySelector("[data-avatar]")?.textContent).toBe("M");
    fireEvent.click(within(own).getByRole("button", { name: "Delete" }));
    fireEvent.click(within(own).getByRole("button", { name: "Delete" }));
    expect(own.contains(await screen.findByRole("alert"))).toBe(true);
    confirm.mockRestore();
  });

  it("c1 a person's messages, thread replies and search hits show their name, never their sub", async () => {
    const { daemon } = chatApp([channelRow("c_search", { name: "search", head: 1 })]);
    daemon.data.chat!.messages.c_search.push(message(1, "warm cache", { replies: 1 }));
    daemon.data.chat!.threads[threadKey("c_search", 1)] = [message(2, "a reply",{ root: 1, by: { kind: "person", sub: "u_jon", device: "d_jon" } })];
    fireEvent.click(await sidebarRow("c_search"));
    const row = await screen.findByTestId("message-row");
    expect(await within(row).findByText("Maya")).toBeTruthy();
    fireEvent.click(within(row).getByTestId("reply-box"));
    expect(await within(await screen.findByTestId("thread-panel")).findByText("Jon")).toBeTruthy();
    const box = screen.getByTestId("thread-composer").querySelector("textarea")!;
    fireEvent.change(box, { target: { value: "@maya check this" } });
    await act(async () => { fireEvent.keyDown(box, { key: "Enter" }); });
    expect(daemon.data.chat!.pending[0]?.root).toBe(1);
    expect(daemon.chatSent[0].mentions).toMatchObject([{ handle: "maya", sub: "u_maya" }]);
    const bar = screen.getByTestId("search-bar");
    fireEvent.change(within(bar).getByLabelText("Search messages"), { target: { value: "warm" } });
    const hit = await within(await screen.findByRole("list", { name: "Results" })).findByRole("listitem");
    await waitFor(() => expect(hit.querySelector("b")!.textContent).toBe("Maya"));
    const view = screen.getByTestId("channel-view");
    expect(view.textContent).not.toMatch(/u_(maya|jon)/);
    expect(view.querySelector('[title^="u_"]')).toBeNull();

    // A read-only channel takes nothing new, in its own box or a thread's.
    cleanup();
    const old = chatApp([channelRow("c_search", { name: "search", head: 1, state: "archived" })]).daemon;
    old.data.chat!.messages.c_search.push(message(1, "warm cache", { replies: 1 }));
    fireEvent.click(await sidebarRow("c_search"));
    fireEvent.click(within(await screen.findByTestId("message-row")).getByTestId("reply-box"));
    await screen.findByTestId("thread-composer");
    for (const id of ["composer", "thread-composer"]) {
      const closed = screen.getByTestId(id).querySelector("textarea")!;
      fireEvent.change(closed, { target: { value: "too late" } });
      await act(async () => { fireEvent.keyDown(closed, { key: "Enter" }); });
      // Read-only, not disabled: a draft left there can still be selected and copied.
      expect([id, old.chatSent.length, closed.readOnly, closed.disabled]).toEqual([id, 0, true, false]);
      fireEvent.paste(closed, { clipboardData: { files: [], getData: () => "line\n".repeat(50) } });
      expect(within(screen.getByTestId(id)).queryByTestId("paste-chip")).toBeNull();
      expect(within(screen.getByTestId(id)).queryByRole<HTMLButtonElement>("button", { name: "Add to message" })?.disabled ?? true).toBe(true);
    }
  });

  it("c1 a person's name on a message opens the person card, and Message opens a direct conversation with them (UC-71)", async () => {
    const { daemon, created } = chatApp([channelRow("c_search", { name: "search", head: 1 })]);
    daemon.data.chat!.messages.c_search.push(message(1, "who wrote this"));
    daemon.data.chat!.people = PEOPLE.map((person) => person.sub === "u_maya" ? { ...person, name: undefined } : person);
    daemon.data.chat!.members.c_search = [{ kind: "person", sub: "u_maya", member: true }];
    fireEvent.click(await sidebarRow("c_search"));
    fireEvent.click(await within(await screen.findByTestId("message-row")).findByRole("button", { name: "@maya" }));
    const card = await screen.findByRole("dialog", { name: "@maya" });
    expect(card.querySelector("[data-avatar]")?.textContent).toBe("M");
    expect(card.textContent).toContain("@maya · member of # search");
    fireEvent.click(within(card).getByRole("button", { name: "Message" }));
    await waitFor(() => expect(created()).toEqual([{ type: "dm", members: [{ kind: "person", id: "u_maya" }] }]));
    await waitFor(() => expect(screen.getByTestId("channel-view").querySelector("section")!.getAttribute("aria-label")).not.toBe("#search"));
    expect(screen.queryByRole("dialog", { name: "@maya" })).toBeNull();
  });

  it("l2 the composer links a Library document and resolves mentions before sentence punctuation", async () => {
    const { daemon, client } = chatApp([channelRow("c_search", { name: "search" })],
      { libraryDocs: [{ doc_id: "doc_plan", title: "Cache plan", kind: "plan" }] });
    daemon.data.chat!.people = [...PEOPLE,
      { kind: "person", sub: "u_dot", handle: "jon." },
      { kind: "person", sub: "u_lee", handle: "ana.lee" }];
    fireEvent.click(await sidebarRow("c_search"));
    await screen.findByTestId("channel-header");
    const box = screen.getByTestId("composer").querySelector("textarea")!;
    const release = deferred<void>();
    const post = client.chatPost.bind(client);
    vi.spyOn(client, "chatPost").mockImplementationOnce(async (...args) => {
      const pending = await post(...args);
      await release.promise;
      return pending;
    });
    fireEvent.change(box, { target: { value: "First message" } });
    fireEvent.keyDown(box, { key: "Enter" });
    await waitFor(() => expect(daemon.chatSent).toHaveLength(1));
    fireEvent.click(screen.getByRole("button", { name: "Add to message" }));
    fireEvent.click(screen.getByRole("button", { name: "Link a Library document" }));
    fireEvent.click(await screen.findByRole("option", { name: /Cache plan/ }));
    await act(async () => { release.done(); });
    expect(screen.getByTestId("library-linked").dataset.doc).toBe("doc_plan");
    const text = "Reviewed by @jon. and @ana.lee. Thanks @maya.";
    fireEvent.change(box, { target: { value: text } });
    fireEvent.keyDown(box, { key: "Escape" });
    fireEvent.keyDown(box, { key: "Enter" });
    await waitFor(() => expect(daemon.chatSent).toHaveLength(2));
    expect(daemon.chatSent[1]).toEqual({ conv: "c_search", text, library: "doc_plan", mentions: [
      { handle: "maya", sub: "u_maya" }, { handle: "jon.", sub: "u_dot" }, { handle: "ana.lee", sub: "u_lee" },
    ] });
    expect(screen.queryByTestId("library-linked")).toBeNull();        // the next message links nothing
  });

  it.each([
    { before: "before", after: "after", shiftKey: false },
    { before: "before\n\nsecond", after: "after\n\nsecond", shiftKey: true },
  ])("uses the matching send key when editing $before", async ({ before, after, shiftKey }) => {
    const onEdit = vi.fn(async () => undefined);
    render(<MessageRow message={{ seq: 2, at: Date.now() / 1000, by: { kind: "person", sub: "u_me", handle: "me2" }, text: before, kind: "message" }}
      me="u_me" onEdit={onEdit} client={{} as DaemonClient} navigate={vi.fn()} />);
    const row = screen.getByTestId("message-row");
    fireEvent.click(within(row).getByRole("button", { name: "Edit" }));
    const box = within(row).getByLabelText<HTMLTextAreaElement>("Edit message");
    expect(box.selectionStart).toBe(before.length);
    expect(fireEvent.keyDown(box, { key: "Enter", shiftKey: !shiftKey })).toBe(true);
    expect(fireEvent.keyDown(box, { key: "Enter", shiftKey, isComposing: true })).toBe(true);
    fireEvent.change(box, { target: { value: "  " } });
    fireEvent.keyDown(box, { key: "Enter", shiftKey });
    expect(onEdit).not.toHaveBeenCalled();
    fireEvent.change(box, { target: { value: after } });
    fireEvent.keyDown(box, { key: "Enter", shiftKey });
    await waitFor(() => expect(row.querySelector('[data-state="editing"]')).toBeNull());
    expect(onEdit.mock.calls).toEqual([[after]]);
  });
});
