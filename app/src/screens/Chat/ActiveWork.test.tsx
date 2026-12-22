import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { useState } from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { DaemonClient } from "../../api/client";
import { DaemonError } from "../../api/errors";
import { createAppStore } from "../../store/store";
import { StoreContext } from "../../store/useStore";
import { FakeDaemon } from "../../test/fakeDaemon";
import type { ChatPostDTO, ChatWorkDTO } from "../../store/chat";
import { SessionsContext, type SessionsFeed } from "../../store/sessions";
import { Composer, type ComposerSend } from "../Session/Chat/Composer";
import type { MentionScope } from "../Session/Visuals/Mentions";
import { ActiveWork, ActiveWorkPanel } from "./ActiveWork";
import { MessageRow } from "./MessageRow";
import { SupervisorChip } from "./SupervisorChip";

afterEach(cleanup);

const WORK: ChatWorkDTO = {
  people: [{ sub: "usr_maya", handle: "maya", name: "Maya", sessions: [
    { session: "s_cache", tag: "maya.cache", goal: "Cache the index", state: "working", branch: "feat/cache", repo: "github.com/acme/search" },
  ] }],
  finished: [],
};

const client = () => ({ chatWork: vi.fn(async () => WORK) }) as unknown as DaemonClient;

function workStore(conv = "c_general") {
  const store = createAppStore();
  store.dispatch({ type: "chat_state", state: { on: true, org: "o1", me: { sub: "usr_me" },
    conversations: [{ conv, type: "channel", name: conv }] } });
  return store;
}

describe("Active work", () => {
  it("keeps a replacement Tell draft when the dismissed Tell finishes", async () => {
    const conv = "c_general";
    const store = workStore(conv);
    store.dispatch({ type: "chat_open", conv });
    let finish!: () => void;
    const held = new Promise<void>((resolve) => { finish = resolve; });
    const api = client();
    api.chatPost = async (_, send) => {
      await held;
      return { client_id: send.client_id, text: send.text };
    };
    render(<StoreContext.Provider value={store}><ActiveWorkPanel client={api} conv={conv} navigate={vi.fn()} onClose={vi.fn()} /></StoreContext.Provider>);
    fireEvent.click(await screen.findByTestId("work-tell"));
    const box = screen.getByRole("textbox");
    fireEvent.change(box, { target: { value: "first" } });
    fireEvent.click(screen.getByTestId("tell-send"));
    fireEvent.keyDown(screen.getByTestId("tell-send"), { key: "Escape" });
    expect(screen.queryByTestId("tell-sheet")).toBeNull();
    fireEvent.click(screen.getByTestId("work-tell"));
    fireEvent.change(screen.getByRole("textbox"), { target: { value: "second" } });
    await act(async () => finish());
    expect(store.getState().chat.open[conv].pending).toHaveLength(1);
    expect(screen.getByRole("textbox")).toHaveProperty("value", "second");
  });

  it("keeps one queued Tell after a lost response but sends an edited note separately", async () => {
    const conv = "c_general";
    const daemon = new FakeDaemon({ chat: {
      state: { on: true, org: "o1", me: { sub: "usr_me" }, conversations: [{ conv, type: "channel", name: "general" }] },
      messages: {}, threads: {}, pending: [], members: {}, people: [], work: { [conv]: WORK },
    } });
    const client = daemon.client();
    const post = client.chatPost.bind(client);
    const lose = async (...args: Parameters<typeof post>) => {
      await post(...args);
      throw new TypeError("connection lost");
    };
    vi.spyOn(client, "chatPost").mockImplementationOnce(lose).mockImplementationOnce(lose).mockImplementationOnce(lose);
    render(<StoreContext.Provider value={workStore()}><ActiveWorkPanel client={client} conv={conv} navigate={vi.fn()} onClose={vi.fn()} /></StoreContext.Provider>);
    fireEvent.click(await screen.findByTestId("work-tell"));
    const box = within(screen.getByTestId("tell-sheet")).getByRole("textbox");
    fireEvent.change(box, { target: { value: "first" } });
    for (let i = 0; i < 2; i++) {
      fireEvent.click(screen.getByTestId("tell-send"));
      await screen.findByRole("alert");
    }
    expect(daemon.chatSent).toHaveLength(2);
    expect(daemon.data.chat!.pending).toHaveLength(1);
    fireEvent.change(box, { target: { value: "second" } });
    fireEvent.click(screen.getByTestId("tell-send"));
    await screen.findByRole("alert");
    fireEvent.change(box, { target: { value: "first" } });
    await act(async () => fireEvent.click(screen.getByTestId("tell-send")));
    expect(daemon.chatSent).toHaveLength(4);
    expect(daemon.data.chat!.pending.map((p) => p.text)).toEqual(["@maya.cache first", "@maya.cache second"]);
  });

  it("hides shared channel work when the daemon switches person first", async () => {
    const store = workStore();
    const daemon = new FakeDaemon({ chat: {
      state: { on: true, org: "o1", me: { sub: "usr_other" }, conversations: [{ conv: "c_general", type: "channel", name: "general" }] },
      messages: {}, threads: {}, pending: [], members: {}, people: [], work: { c_general: WORK },
    } });
    render(<StoreContext.Provider value={store}><ActiveWorkPanel client={daemon.client()} conv="c_general" navigate={vi.fn()} onClose={vi.fn()} /></StoreContext.Provider>);
    await waitFor(() => expect(screen.getByTestId("active-work").dataset.state).not.toBe("loading"));
    expect(screen.queryByTestId("work-row")).toBeNull();
    expect(screen.getByTestId("active-work").dataset.state).toBe("failed");
  });

  it("s3 Active work lists a teammate's session", async () => {
    render(<StoreContext.Provider value={workStore()}><ActiveWork client={client()} conv="c_general" onTell={vi.fn()} onStatus={vi.fn()} onOpenLog={vi.fn()} navigate={vi.fn()} /></StoreContext.Provider>);
    expect((await screen.findByTestId("work-row")).textContent).toContain("maya.cache");
  });

  it("s3 a channel whose repository has no sessions shows Active work's empty line", async () => {
    // # billing: the person is listed, with no session in the channel's repository.
    const none = { chatWork: vi.fn(async (): Promise<ChatWorkDTO> => ({ people: [{ sub: "usr_me", handle: "me", sessions: [] }], finished: [] })) } as unknown as DaemonClient;
    render(<StoreContext.Provider value={workStore("c_billing")}><ActiveWork client={none} conv="c_billing" onTell={vi.fn()} onStatus={vi.fn()} onOpenLog={vi.fn()} navigate={vi.fn()} /></StoreContext.Provider>);
    await waitFor(() => expect(screen.getByTestId("active-work").dataset.state).toBe("loaded"));
    expect(screen.getByTestId("work-empty")).toBeTruthy();
    expect(screen.queryByTestId("work-person")).toBeNull();
    expect(screen.queryByTestId("work-row")).toBeNull();
  });

  it("s3 Tell and Check status work from a row", async () => {
    const onTell = vi.fn();
    const onStatus = vi.fn();
    render(<StoreContext.Provider value={workStore()}><ActiveWork client={client()} conv="c_general" onTell={onTell} onStatus={onStatus} onOpenLog={vi.fn()} navigate={vi.fn()} /></StoreContext.Provider>);
    fireEvent.click(await screen.findByTestId("work-tell"));
    fireEvent.click(screen.getByTestId("work-status"));
    expect(onTell).toHaveBeenCalledWith(expect.objectContaining({ session: "s_cache" }));
    expect(onStatus).toHaveBeenCalledWith(expect.objectContaining({ session: "s_cache" }));
  });

  it("UC-66 one's own session on this machine opens as itself from its row, not as a transcript", async () => {
    const feed = { repoOf: (root: string) => (root === "s_mine" ? "/repos/search" : null) } as unknown as SessionsFeed;
    const mine: ChatWorkDTO = { people: [{ sub: "usr_me", handle: "me", sessions: [
      { session: "s_mine", root_id: "s_mine", mine: true, sub: "usr_me", device: "d_me", tag: "me.migrate", state: "working" },
    ] }], finished: [] };
    const work = { chatWork: vi.fn(async () => mine) } as unknown as DaemonClient;
    const navigate = vi.fn();
    render(<StoreContext.Provider value={workStore()}><SessionsContext.Provider value={feed}>
      <ActiveWorkPanel client={work} conv="c_general" navigate={navigate} onClose={vi.fn()} />
    </SessionsContext.Provider></StoreContext.Provider>);
    fireEvent.click(await screen.findByTestId("work-open"));
    expect(navigate).toHaveBeenCalledWith({ screen: "session", root: "s_mine", repo: "/repos/search" });
  });

  describe("latest_turn: Check status reads the session's latest turn through the access-aware reader", () => {
    const CONV = "c_general";
    const LIVE: ChatWorkDTO = { people: [{ sub: "usr_maya", handle: "maya", sessions: [
      { session: "s_cache", sub: "usr_maya", device: "d1", tag: "maya.cache", state: "working" },
    ] }], finished: [] };
    const say = (seq: number, content: string) => ({ v: 1, seq, ts: 1_764_756_000 + seq, type: "assistant", content, stop_reason: "end_turn", tool_calls: [] });
    const turn = (seq: number, content: string) => [{ v: 1, seq, ts: 1_764_756_000 + seq, type: "turn_start", content: "go" }, say(seq + 1, content)];
    const chatState = (over: Record<string, unknown> = {}) => ({
      type: "chat_state" as const,
      state: { on: true, org: "o1", me: { sub: "u_me" }, conversations: [{ conv: CONV, type: "channel", name: "general" }], ...over },
    });
    const status = async (read: ReturnType<typeof vi.fn>) => {
      const store = createAppStore();
      store.dispatch(chatState({ settings: { transcripts: true } }));
      const c = { chatWork: vi.fn(async () => LIVE), chatSessionLog: read } as unknown as DaemonClient;
      render(<StoreContext.Provider value={store}><ActiveWorkPanel client={c} conv={CONV} navigate={vi.fn()} onClose={vi.fn()} /></StoreContext.Provider>);
      fireEvent.click(await screen.findByTestId("work-status"));
      return { store, last: () => screen.getByTestId("status-last") };
    };

    it("reads on past the first page, so the newest turn is the one shown", async () => {
      const read = vi.fn(async (_o: string, _d: string, _s: string, q: { via: string; after?: number }) => q.after === 100
        ? { events: turn(101, "newest words"), head: 103, more: false }
        : { events: turn(1, "oldest words"), head: 100, more: true });
      const { last } = await status(read);
      await waitFor(() => expect(last().dataset.state).toBe("loaded"));
      expect(last().textContent).toContain("newest words");
    });

    it("reports a later page that failed without an access denial, not the earlier pages as current", async () => {
      const read = vi.fn(async (_o: string, _d: string, _s: string, q: { via: string; after?: number }) => {
        if (q.after) throw new DaemonError("server", "page two broke", 500);
        return { events: turn(1, "stale words"), head: 2, more: true };
      });
      const { last } = await status(read);
      await waitFor(() => expect(last().dataset.state).toBe("failed"));
      expect(last().textContent).not.toContain("stale words");
    });

    it("withdraws the excerpt when transcripts are switched off while the sheet stays open", async () => {
      const { store, last } = await status(vi.fn(async () => ({ events: turn(1, "secret words"), head: 2, more: false })));
      await waitFor(() => expect(last().textContent).toContain("secret words"));
      act(() => store.dispatch(chatState({ settings: { transcripts: false } })));
      expect(last().dataset.state).toBe("withdrawn");
      expect(last().textContent).not.toContain("secret words");
    });

    it("drops a page still on its way, and what the first page read, when access is revoked mid-read", async () => {
      let second: (page: unknown) => void = () => {};
      const read = vi.fn((_o: string, _d: string, _s: string, q: { via: string; after?: number }) => q.after
        ? new Promise((resolve) => { second = resolve; })
        : Promise.resolve({ events: turn(1, "first page words"), head: 2, more: true }));
      const { store, last } = await status(read);
      await waitFor(() => expect(read).toHaveBeenCalledTimes(2));
      act(() => store.dispatch({ type: "chat_conv", conv: CONV, row: null }));
      await act(async () => second({ events: turn(3, "late words"), head: 4, more: false }));
      expect(last().dataset.state).toBe("withdrawn");
      expect(last().textContent).not.toContain("words");
    });

    it("withdraws the excerpt when a later page is refused", async () => {
      const read = vi.fn(async (_o: string, _d: string, _s: string, q: { via: string; after?: number }) => {
        if (q.after) throw new DaemonError("forbidden", "no", 403);
        return { events: turn(1, "first page words"), head: 2, more: true };
      });
      const { last } = await status(read);
      await waitFor(() => expect(last().dataset.state).toBe("withdrawn"));
      expect(last().textContent).not.toContain("first page words");
    });
  });

  it("s3 the chip shows the tag and the goal", () => {
    render(<SupervisorChip tag="maya.cache" owner="maya" goal="Cache the index" />);
    const chip = screen.getByTestId("supervisor-chip");
    expect(chip.textContent).toContain("maya.cache");
    expect(chip.textContent).toContain("Cache the index");
  });

  it("s3 the picker finds a teammate's session by its goal, and picking it mentions the session", async () => {
    const people: MentionScope = { repliesReach: false, here: true, people: [
      { key: "usr_maya", name: "maya", group: "member" },
      { key: "s_cache", name: "maya.cache", group: "supervisor", session: { sub: "usr_maya", owner: "maya", tag: "cache", goal: "Cache the index" } },
      { key: "s_layout", name: "maya.layout", group: "supervisor", session: { sub: "usr_maya", owner: "maya", tag: "layout", goal: "Lay out the results page" } },
    ] };
    const onSend = vi.fn(async () => undefined);
    function Box() {
      const [text, setText] = useState("");
      return <Composer value={text} onText={setText} onSend={onSend} placeholder="Message #general" draftKey="s3-picker" attach={false} people={people} />;
    }
    render(<Box />);
    const box = screen.getByPlaceholderText("Message #general") as HTMLTextAreaElement;
    // "@maya lay": Maya's supervisor whose goal has a word starting "lay", and nothing else.
    fireEvent.change(box, { target: { value: "@maya lay", selectionStart: 9, selectionEnd: 9 } });
    const options = within(screen.getByTestId("mention-list")).getAllByRole("option");
    expect(options.map((o) => o.dataset.key)).toEqual(["s_layout"]);
    fireEvent.click(options[0]);
    fireEvent.change(box, { target: { value: `${box.value}is it done?` } });
    fireEvent.keyDown(box, { key: "Enter" });
    await waitFor(() => expect(onSend).toHaveBeenCalled());
    expect((onSend.mock.calls[0] as unknown as [ComposerSend])[0].mentions).toEqual([{ handle: "maya.layout", sub: "usr_maya", session: "s_layout", tag: "layout" }]);
  });

  it("s3 a tag rename leaves earlier messages unchanged", () => {
    const earlier: ChatPostDTO = {
      seq: 3, text: "@maya.cache what is left?", kind: "tell", by: { kind: "person", sub: "usr_me" },
      mentions: [{ handle: "maya.cache", sub: "usr_maya", session: "s_cache", tag: "maya.index" }],
    };
    render(<MessageRow message={earlier} me="usr_me" client={client()} navigate={vi.fn()} />);
    expect(screen.getByText(/@maya\.cache/)).toBeTruthy();
  });

  it("UC-23 a passed-on message says which session got it and how, to everyone (F-inbox-supervisors-2)", () => {
    const passed: ChatPostDTO = {
      seq: 4, text: "can the rewrite keep the old doc ids?", kind: "message", by: { kind: "person", sub: "usr_jon", handle: "jon" },
      passed: [{ handle: "me", tag: "index", session: "s_index", as: "instruction" }],
    };
    render(<MessageRow message={passed} me="usr_maya" client={client()} navigate={vi.fn()} />);
    expect(document.querySelector("[data-passed=instruction]")?.textContent).toContain("@me.index");
  });
});
