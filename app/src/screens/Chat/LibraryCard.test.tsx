import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { DaemonClient } from "../../api/client";
import type { ChatPostDTO } from "../../store/chat";
import { PLAN_EVENTS_SETTLE_MS } from "../../store/libraryReader";
import { createAppStore } from "../../store/store";
import { FakeDaemon } from "../../test/fakeDaemon";
import { StoreContext, useAppState } from "../../store/useStore";
import { AskTeammate, useAskTeammate } from "../Library/AskTeammate";
import { PendingRow } from "./Pending";
import { MessageRow } from "./MessageRow";
import { ChatPeopleProvider } from "./people";

afterEach(cleanup);

const ME = "usr_me";
const message: ChatPostDTO = {
  id: "c_general:4", seq: 4, at: 1, text: "the plan", by: { kind: "person", sub: "usr_maya", name: "Maya" },
  library: [{ doc: "doc_plan", title: "Billing plan", kind: "plan" }],
};

function chatStore(sub = ME) {
  const store = createAppStore();
  store.dispatch({ type: "chat_state", state: { on: true, org: "team", me: { sub }, conversations: [] } });
  return store;
}

describe("l2 Library in chat", () => {
  it("library_actor keeps a stale card from reading the daemon's new account or sharing its lookup", async () => {
    const other = "usr_other";
    let release!: () => void;
    const pending = new Promise<void>((resolve) => { release = resolve; });
    const client = {
      async chatLibraryLinks(doc, account) {
        if (account && (account.org !== "team" || account.sub !== other)) {
          await pending;
          throw new Error("account_changed");
        }
        return { links: [{ doc, stage: "approved" }] };
      },
    } satisfies Pick<DaemonClient, "chatLibraryLinks">;
    const card = (sub: string, post = message) => render(
      <StoreContext.Provider value={chatStore(sub)}>
        <MessageRow message={post} me={sub} client={client as DaemonClient} navigate={vi.fn()} />
      </StoreContext.Provider>
    ).container;
    const stale = card(ME, { ...message, library: [{ ...message.library![0], stage: "in-review" }] });
    const fallback = stale.querySelector<HTMLElement>('[data-doc="doc_plan"]')!;
    expect(fallback.querySelector("[data-stage]")).toBeNull();
    expect(fallback.dataset.access).toBe("unknown");
    const fresh = card(other);
    await act(async () => release());
    expect(fallback.querySelector("[data-stage]")).toBeNull();
    expect(fallback.dataset.access).toBe("unknown");
    expect(fresh.querySelector("[data-stage=approved]")).toBeTruthy();
  });

  it("shares a document read across cards and keeps it when channel messages are rebuilt", async () => {
    const chatLibraryLinks = vi.fn(async () => ({ links: [{ doc: "doc_plan", access: false }] }));
    const client = { chatLibraryLinks } as unknown as DaemonClient;
    const navigate = vi.fn();
    const rows = (ids: string[]) => ids.map((id) => (
      <MessageRow key={id} message={{ ...message, id, library: message.library!.map((link) => ({ ...link })) }}
        me={ME} client={client} navigate={navigate} />
    ));
    const store = chatStore();
    const { rerender } = render(rows(["first", "second"]), {
      wrapper: ({ children }) => <StoreContext.Provider value={store}>{children}</StoreContext.Provider>,
    });
    await waitFor(() => expect(screen.getAllByTestId("chat-library-card").map((card) => card.dataset.access))
      .toEqual(["closed", "closed"]));
    await act(async () => rerender(rows(["first", "second"])));

    expect(screen.getAllByTestId("chat-library-card").map((card) => card.dataset.access))
      .toEqual(["closed", "closed"]);
    expect(chatLibraryLinks).toHaveBeenCalledTimes(1);
  });

  it("distinguishes an empty back-link read from a confirmed denial and keeps that denial on failed reads", async () => {
    let answer!: { resolve(links: { links: [] }): void; reject(e: Error): void };
    const chatLibraryLinks = vi.fn<DaemonClient["chatLibraryLinks"]>()
      .mockResolvedValueOnce({ links: [] })
      .mockImplementationOnce(async () => ({ links: [{ doc: "doc_plan", access: false }] }))
      .mockImplementation(() => new Promise((resolve, reject) => { answer = { resolve, reject }; }));
    const store = chatStore();
    render(<StoreContext.Provider value={store}>
      <MessageRow message={message} me={ME} client={{ chatLibraryLinks } as unknown as DaemonClient} navigate={vi.fn()} />
    </StoreContext.Provider>);
    const access = () => screen.getByTestId("chat-library-card").dataset.access;
    await screen.findByText(/couldn’t check the plan/i);
    expect(access()).toBe("unknown");
    const changed = (id: number) => act(async () => store.dispatch({ type: "stream", message: {
      type: "event", id, ts: 1, kind: "visual.plan_changed", payload: { doc_id: "doc_plan" },
      root_id: null, repo_root: null, agent_id: null, workspace_id: null, task_id: null,
    } }));
    await changed(1);
    await waitFor(() => expect(access()).toBe("closed"));
    await changed(2);
    expect(access()).toBe("closed");
    await act(async () => answer.reject(new Error("offline")));
    expect(access()).toBe("closed");
    await changed(3);
    await act(async () => answer.resolve({ links: [] }));
    expect(chatLibraryLinks).toHaveBeenCalledTimes(4);
    expect(access()).toBe("closed");
  });

  it("refreshes only the changed document and ignores its older in-flight read", async () => {
    type Links = Awaited<ReturnType<DaemonClient["chatLibraryLinks"]>>;
    let resolveOld!: (links: Links) => void;
    const old = new Promise<Links>((resolve) => { resolveOld = resolve; });
    const chatLibraryLinks = vi.fn<DaemonClient["chatLibraryLinks"]>()
      .mockImplementation(async (doc) => ({ links: [{ doc, stage: doc === "doc_plan" ? "approved" : "drafting" }] }))
      .mockImplementationOnce(() => old);
    const client = { chatLibraryLinks } as unknown as DaemonClient;
    const store = chatStore();
    const navigate = vi.fn();
    const rows = () => (
      <StoreContext.Provider value={store}>
        {["doc_plan", "doc_plan", "doc_other"].map((doc, index) => (
          <MessageRow key={index} message={{ ...message, id: String(index), library: [{ doc }] }}
            me={ME} client={client} navigate={navigate} />
        ))}
      </StoreContext.Provider>
    );
    const stages = () => screen.getAllByTestId("chat-library-card")
      .map((card) => card.querySelector<HTMLElement>("[data-stage]")?.dataset.stage);
    const { rerender } = render(rows());
    await waitFor(() => expect(stages()).toEqual([undefined, undefined, "drafting"]));
    await act(async () => rerender(rows()));
    expect(chatLibraryLinks).toHaveBeenCalledTimes(2);

    await act(async () => store.dispatch({ type: "stream", message: {
      type: "event", id: 1, ts: 1, kind: "visual.plan_changed", payload: { doc_id: "doc_plan" },
      root_id: null, repo_root: null, agent_id: null, workspace_id: null, task_id: null,
    } }));
    expect(stages()).toEqual(["approved", "approved", "drafting"]);
    expect(chatLibraryLinks).toHaveBeenCalledTimes(3);
    await act(async () => resolveOld({ links: [{ doc: "doc_plan", stage: "in-review" }] }));
    expect(stages()).toEqual(["approved", "approved", "drafting"]);

    vi.useFakeTimers();
    try {
      chatLibraryLinks.mockImplementation(async (doc) => ({ links: [{ doc, stage: "building" }] }));
      // Standalone ChatScope forwards bus messages without a stream cursor.
      for (const ts of [2, 3]) await act(async () => store.dispatch({ type: "stream", message: {
        type: "event", id: 0, ts, kind: "chat.changed", payload: { org: "team", what: "plan", conv: "c_general", doc: "doc_plan" },
        root_id: null, repo_root: null, agent_id: null, workspace_id: null, task_id: null,
      } }));
      await act(async () => vi.advanceTimersByTimeAsync(PLAN_EVENTS_SETTLE_MS));
      expect(stages()).toEqual(["building", "building", "drafting"]);
      expect(chatLibraryLinks).toHaveBeenCalledTimes(4);
    } finally {
      vi.useRealTimers();
    }
  });

  it("shows who the plan waits on and lets every reader open it", async () => {
    const store = chatStore();
    const navigate = vi.fn();
    const conv = { conv: "c_general", type: "channel" };
    const state = { on: true, org: "team", me: { sub: ME }, conversations: [conv] };
    store.dispatch({ type: "chat_state", state });
    const signOffs = [{ sub: "u_jon", rev: 2 }, { sub: ME, rev: 1 }];
    const review = { rev: 2, reviewers: [ME, "u_jon"].map((sub) => ({ sub, required: true })), sign_offs: signOffs };
    const legacyPlan = { ...message, library: [{ ...message.library![0], kind: "design" }] };
    const daemon = new FakeDaemon({
      libraryDocs: [{ doc_id: "doc_plan", kind: "feature", title: "Billing plan", design: review }],
      chat: { state, messages: { c_general: [legacyPlan] }, threads: {}, pending: [], members: {}, people: [
        { sub: "usr_maya", name: "Maya", kind: "person" }, { sub: "u_jon", name: "Jon", kind: "person" },
      ] },
    });
    const client = daemon.client();
    const loadLinks = client.chatLibraryLinks.bind(client);
    const summary = "Reconcile invoices against the new billing records.";
    let canSign: boolean | null = null;
    let changesRequested = false;
    let building = false;
    vi.spyOn(client, "chatLibraryLinks").mockImplementation(async (...args) => {
      const links = await loadLinks(...args);
      if (links.review) Object.assign(links.review, { can_sign_off: canSign, changes_requested: changesRequested });
      // Older daemons can return the reader model's kind alongside the review.
      for (const link of links.links) Object.assign(link, { kind: "feature", author: "usr_maya", summary },
        building ? { stage: "building", builder: "u_jon", parts_built: 2, parts_total: 5 } : {});
      return links;
    });
    render(<StoreContext.Provider value={store}>
      <ChatPeopleProvider client={client} conv="c_general">
        <MessageRow message={legacyPlan} me={ME} client={client} navigate={navigate} />
      </ChatPeopleProvider>
    </StoreContext.Provider>);
    const element = screen.getByTestId("chat-library-card");
    const card = within(element);
    expect(card.getByText("Plan")).toBeTruthy();
    await card.findByText(summary);
    expect(element.querySelector(".text-sap")).toBeNull();

    const refresh = (id: number) => act(async () => store.dispatch({ type: "stream", message: {
      type: "event", id, ts: id, kind: "visual.plan_changed", payload: { doc_id: "doc_plan" },
      root_id: null, repo_root: null, agent_id: null, workspace_id: null, task_id: null,
    } }));
    canSign = true;
    await refresh(1);
    expect((await card.findByText(/your approval is next/i)).classList.contains("text-sap")).toBe(true);
    await card.findByText(/Jon has approved/);
    fireEvent.click(card.getByRole("button", { name: "Open plan" }));
    expect(navigate).toHaveBeenCalledWith({ screen: "shared-design", doc: "doc_plan", title: "Billing plan" });

    signOffs[0] = { sub: "u_jon", rev: 1 };
    signOffs[1] = { sub: ME, rev: 2 };
    await refresh(2);
    expect((await card.findByText(/waiting for Jon/i)).classList.contains("text-sap")).toBe(false);

    // The Library can still be waiting on a policy after every named reviewer has signed.
    signOffs[0] = { sub: "u_jon", rev: 2 };
    await refresh(3);
    expect(element.querySelector("[data-stage=in-review]")).toBeTruthy();
    expect(card.queryByText(/nothing needed from you/i)).toBeNull();

    signOffs[0] = { sub: "u_jon", rev: 1 };
    changesRequested = true;
    await refresh(4);
    await card.findByText(/changes requested/i);
    expect(card.queryByText(/waiting for Jon/i)).toBeNull();

    signOffs[0] = { sub: "u_jon", rev: 2 };
    changesRequested = false;
    building = true;
    await refresh(5);
    await card.findByText(/nothing needed from you/i);
    expect(card.getByText(/2 of 5/)).toBeTruthy();
    expect(element.querySelector(".text-sap")).toBeNull();
    expect(card.getAllByRole("button")).toEqual([card.getByRole("button", { name: "Open plan" })]);
  });

  it("labels a closed attachment and lets the reader ask for access once", async () => {
    let finish!: () => void;
    const pending = new Promise<void>((resolve) => { finish = resolve; });
    const writeSharedDesign = vi.fn(() => pending);
    const client = {
      chatLibraryLinks: async () => ({ links: [{ doc: "doc_plan", access: false, stage: "approved" }] }),
      writeSharedDesign,
    } as unknown as DaemonClient;
    render(<StoreContext.Provider value={chatStore()}>
      <MessageRow message={message} me={ME} client={client} navigate={vi.fn()} />
    </StoreContext.Provider>);
    const card = await screen.findByTestId("chat-library-card");
    await waitFor(() => expect(card.dataset.access).toBe("closed"));
    expect(within(card).getByText("Plan")).toBeTruthy();
    expect(card.querySelector("[data-action=library-open], a, [data-stage]")).toBeNull();
    const ask = within(card).getByRole("button", { name: "Ask for access" });
    act(() => {
      fireEvent.click(ask);
      fireEvent.click(ask);
    });
    await act(async () => finish());
    expect(within(card).getByRole("status").dataset.state).toBe("sent");
    expect(ask.isConnected).toBe(false);
    expect(writeSharedDesign).toHaveBeenCalledTimes(1);
  });

  it("resubmits a lost teammate request once per recipient and clears it on account change", async () => {
    const conv = "c_backlog";
    const state = { on: true, org: "team", me: { sub: ME }, conversations: [{ conv, type: "channel" as const, name: "backlog" }] };
    const store = createAppStore();
    store.dispatch({ type: "chat_state", state });
    const daemon = new FakeDaemon({ chat: { state, messages: {}, threads: {}, pending: [], people: [],
      members: { [conv]: [{ sub: "usr_jon", kind: "person", can_take_plan: true }, { sub: "usr_ana", kind: "person", can_take_plan: true }] } } });
    const client = daemon.client();
    const ask = client.chatAskTeammate.bind(client);
    vi.spyOn(client, "chatAskTeammate").mockImplementation(async (...args) => {
      await ask(...args);
      throw new TypeError("connection lost");
    });
    function Board() {
      const props = useAskTeammate(client);
      return props && <AskTeammate {...props} docId="doc_plan" title="Billing plan" />;
    }
    const { container } = render(<StoreContext.Provider value={store}><Board /></StoreContext.Provider>);
    fireEvent.click(container.querySelector("[data-action=ask-teammate]")!);
    const [where, who] = screen.getAllByRole("combobox");
    fireEvent.change(where, { target: { value: conv } });
    await waitFor(() => expect(who.querySelector('option[value="usr_jon"]')).toBeTruthy());
    const send = async () => {
      fireEvent.click(container.querySelector("[data-action=ask-teammate-send]")!);
      await screen.findByRole("alert");
    };
    fireEvent.change(who, { target: { value: "usr_jon" } });
    await send();
    await send();
    expect(daemon.chatAsks).toHaveLength(2);
    expect(daemon.data.chat!.pending).toHaveLength(1);
    fireEvent.change(who, { target: { value: "usr_ana" } });
    await send();
    expect(daemon.data.chat!.pending).toHaveLength(2);
    fireEvent.change(who, { target: { value: "usr_jon" } });
    await send();
    expect(daemon.chatAsks).toHaveLength(4);
    expect(daemon.data.chat!.pending).toHaveLength(2);
    act(() => store.dispatch({ type: "chat_state", state: { ...state, me: { sub: "usr_other" } } }));
    expect(container.querySelector("[data-field=ask-teammate-form]")).toBeNull();
  });

  it("l2 Ask a teammate excludes former members, queues a plan request and exposes a refusal in the channel", async () => {
    const store = createAppStore();
    const conv = "c_backlog";
    store.dispatch({ type: "chat_state", state: { on: true, org: "team", me: { sub: ME },
      conversations: [{ conv, type: "channel", name: "backlog" }, { conv: "c_other", type: "channel" }] } });
    store.dispatch({ type: "chat_open", conv });
    store.dispatch({ type: "chat_open", conv: "c_other" });
    let jonMember = true;
    let anaMember = true;
    const client = {
      chatMembers: async (channel: string) => ({ members: [
        { kind: "person", sub: "usr_jon", name: "Jon", member: jonMember, can_take_plan: true }, { kind: "person", sub: ME, name: "Me" },
        { kind: "person", sub: "usr_ana", member: channel !== conv && anaMember, can_take_plan: true },
        { kind: "person", sub: "usr_bea", can_take_plan: false },
        { kind: "person", sub: "usr_hari" },
      ] }),
      chatAskTeammate: async (channel: string) => ({ client_id: "k", conv: channel, state: "waiting" }),
      chatSendAgain: async () => ({ client_id: "k", conv, state: "waiting", text: "" }),
      chatDiscard: async () => ({}),
    } as unknown as DaemonClient;
    function BoardAndChannel() {
      const ask = useAskTeammate(client);
      const pending = useAppState((s) => s.chat.open[conv]?.pending);
      return <>
        {ask && <AskTeammate {...ask} docId="doc_plan" title="Billing plan" />}
        {pending?.map((p) => <PendingRow key={p.client_id} client={client} pending={p} me={ME} />)}
      </>;
    }
    const { container } = render(<StoreContext.Provider value={store}><BoardAndChannel /></StoreContext.Provider>);
    fireEvent.click(screen.getByRole("button", { name: "Ask a teammate…" }));
    let where = screen.getByLabelText("Conversation to ask in");
    let who = screen.getByLabelText<HTMLSelectElement>("Teammate to ask");
    await act(async () => fireEvent.change(where, { target: { value: "c_other" } }));
    fireEvent.change(who, { target: { value: "usr_jon" } });
    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    jonMember = false;
    await act(async () => fireEvent.click(screen.getByRole("button", { name: "Ask a teammate…" })));
    where = screen.getByLabelText("Conversation to ask in");
    who = screen.getByLabelText<HTMLSelectElement>("Teammate to ask");
    const send = container.querySelector<HTMLButtonElement>("[data-action=ask-teammate-send]")!;
    expect(send.disabled).toBe(true);
    expect([...who.options].map((o) => o.value)).toEqual(["", "usr_ana"]);
    fireEvent.change(who, { target: { value: "usr_ana" } });
    expect(send.disabled).toBe(false);
    anaMember = false;
    jonMember = true;
    await act(async () => store.dispatch({ type: "stream", message: {
      type: "event", id: 1, ts: 1, kind: "chat.changed", payload: { org: "team", what: "message", conv: "c_other", seq: 2 },
      root_id: null, repo_root: null, agent_id: null, workspace_id: null, task_id: null,
    } }));
    expect(send.disabled).toBe(true);
    expect([...who.options].map((o) => o.value)).toEqual(["", "usr_jon"]);
    fireEvent.change(who, { target: { value: "usr_jon" } });
    jonMember = false;
    anaMember = true;
    await act(async () => fireEvent.click(send));
    expect(send.disabled).toBe(true);
    expect(who.value).toBe("");
    expect(store.getState().chat.open.c_other!.pending).toHaveLength(0);
    fireEvent.change(who, { target: { value: "usr_ana" } });
    expect(send.disabled).toBe(false);
    jonMember = true;
    await act(async () => fireEvent.change(where, { target: { value: conv } }));
    expect(who.disabled).toBe(false);
    expect([...who.options].map((o) => o.value)).toEqual(["", "usr_jon"]);
    expect(who.value).toBe("");
    expect(send.disabled).toBe(true);
    fireEvent.change(who, { target: { value: "usr_jon" } });
    fireEvent.click(send);
    expect((await screen.findByText("Request queued. Check the conversation for updates.")).dataset.state).toBe("queued");
    const pending = store.getState().chat.open[conv]!.pending[0]!;
    expect(pending.operation).toBe("request");
    expect(pending.text).toContain("Billing plan");
    const refuse = () => {
      const { gen, open } = store.getState().chat;
      const w = open[conv]!;
      act(() => store.dispatch({ type: "chat_page", conv, gen, opened: w.opened, asked: w.asked + 1,
        page: { messages: [], more: false, pending: [{ ...pending, state: "refused", code: "not_member" }] } }));
    };
    refuse();
    expect(screen.getByRole("alert").textContent).toContain("not_member");
    expect(container.querySelector('[data-operation="request"]')?.textContent).toContain("Billing plan");
    await act(async () => fireEvent.click(screen.getByRole("button", { name: "Send again" })));
    expect(container.querySelector('[data-state="waiting"]')).toBeTruthy();
    expect(container.querySelector('[data-operation="request"]')?.textContent).toContain("Billing plan");
    refuse();
    await act(async () => fireEvent.click(screen.getByRole("button", { name: "Discard" })));
    expect(store.getState().chat.open[conv]!.pending).toHaveLength(0);
  });
});
