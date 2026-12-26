import { act, cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { DaemonError, type DaemonClient } from "../../api/client";
import type { ChatConvDTO } from "../../store/chat";
import { createAppStore } from "../../store/store";
import { StoreContext } from "../../store/useStore";
import { FakeDaemon } from "../../test/fakeDaemon";
import { Members } from "./Members";
import { PersonCard } from "./PersonCard";

afterEach(cleanup);

it("opens a direct conversation from the member's row", async () => {
  const channel = { conv: "c", type: "channel" };
  const state = { on: true, org: "org", me: { sub: "one" }, conversations: [channel] };
  const daemon = new FakeDaemon({ chat: { state, members: { c: [{ sub: "maya", name: "Maya Chen" }] },
    messages: { c: [] }, threads: {}, pending: [], people: [] } });
  const store = createAppStore();
  store.dispatch({ type: "chat_state", state: structuredClone(state) });
  const navigate = vi.fn();
  const onClose = vi.fn();
  render(<StoreContext.Provider value={store}>
    <Members client={daemon.client()} conv={channel} onClose={onClose} navigate={navigate} />
  </StoreContext.Provider>);
  const roster = await screen.findByRole("list", { name: "Members" });
  await act(async () => { fireEvent.click(within(roster).getByRole("button", { name: "Message" })); });
  const dm = state.conversations.find((row) => row.type === "dm");
  expect(dm).toBeDefined();
  expect(store.getState().chat.convs[dm!.conv]).toMatchObject({ type: "dm" });
  expect(onClose).toHaveBeenCalledOnce();
  expect(navigate).toHaveBeenCalledWith({ screen: "chat", conv: dm!.conv });
});

describe("member_account", () => {
  it.each(["add", "remove", "group", "message"] as const)("refuses %s after the daemon switches people", async (action) => {
    const row = { conv: "c", type: action === "group" ? "dm" : "channel" };
    const state = { on: true, org: "org", me: { sub: "one", handle: "one" }, conversations: [row] };
    const members = { c: [{ sub: "maya", name: "Maya" }] };
    const daemon = new FakeDaemon({ chat: { state, members, messages: { c: [] }, threads: {}, pending: [],
      people: [{ kind: "person", sub: "jon", name: "Jon" }] } });
    const client = daemon.client();
    const store = createAppStore();
    store.dispatch({ type: "chat_state", state: structuredClone(state) });
    render(<StoreContext.Provider value={store}>
      {action === "message"
        ? <PersonCard client={client} sub="maya" name="Maya" anchor={document.body} onClose={vi.fn()} navigate={vi.fn()} />
        : <Members client={client} conv={row} onClose={vi.fn()} />}
    </StoreContext.Provider>);
    if (action === "add" || action === "group") {
      await screen.findByRole("option", { name: "Jon" });
      fireEvent.change(screen.getByRole("combobox"), { target: { value: "person:jon" } });
      fireEvent.click(screen.getByRole("button", { name: "Add" }));
    }
    const name = { add: /Add 1 to/, remove: /Remove Maya/, group: /Start a group/, message: /Message/ }[action];
    const control = await screen.findByRole("button", { name });
    state.me = { sub: "two", handle: "two" };
    await act(async () => { fireEvent.click(control); });
    expect(members.c.map((m) => m.sub)).toEqual(["maya"]);
    expect(state.conversations).toHaveLength(1);
    expect(screen.getByRole("alert")).toBeTruthy();
  });

  it("drops a DM reply after the store switches people", async () => {
    const store = createAppStore();
    const signIn = (sub: string) => store.dispatch({ type: "chat_state", state: {
      on: true, org: "org", me: { sub, handle: sub }, conversations: [],
    } });
    signIn("one");
    let resolve!: (value: ChatConvDTO) => void;
    const pending = new Promise<ChatConvDTO>((done) => { resolve = done; });
    const client = { chatCreate: () => pending } as unknown as DaemonClient;
    const navigate = vi.fn();
    render(<StoreContext.Provider value={store}>
      <PersonCard client={client} sub="maya" name="Maya" anchor={document.body} onClose={vi.fn()} navigate={navigate} />
    </StoreContext.Provider>);
    fireEvent.click(screen.getByRole("button"));
    act(() => signIn("two"));
    await act(async () => { resolve({ conv: "private", type: "dm" }); });
    expect(store.getState().chat.convs.private).toBeUndefined();
    expect(navigate).not.toHaveBeenCalled();
  });
});

describe("link_version", () => {
  const link = (name: string) => ({ address: name, repo_root: "/" + name });

  async function openLinks() {
    const row = { conv: "c", type: "channel", version: 1, links: [link("A")] };
    const state = { on: true, org: "org", me: { sub: "one", handle: "one" }, conversations: [row] };
    const daemon = new FakeDaemon({
      repos: ["A", "B", "C"].map((name) => ({ name, repo_root: "/" + name })),
      chat: { state, messages: { c: [] }, threads: {}, pending: [], members: {}, people: [],
        addresses: { "/A": "A", "/B": "B", "/C": "C" } },
    });
    const client = daemon.client();
    const store = createAppStore();
    store.dispatch({ type: "chat_state", state: structuredClone(state) });
    const sheet = () => <StoreContext.Provider value={store}>
      <Members client={client} conv={store.getState().chat.convs.c} onClose={vi.fn()} />
    </StoreContext.Provider>;
    const { rerender } = render(sheet());
    await screen.findByRole("checkbox", { name: "A" });
    const refresh = () => {
      row.version++;
      row.links = [link("A"), link("C")];
      store.dispatch({ type: "chat_conv", conv: "c", row: structuredClone(row) });
      rerender(sheet());
    };
    const save = () => act(async () => { fireEvent.click(screen.getByRole("button", { name: "Save links" })); });
    return { row, state, refresh, save };
  }

  it("protects refreshed links from a stale draft", async () => {
    const { row, refresh, save } = await openLinks();
    fireEvent.click(screen.getByRole("checkbox", { name: "B" }));
    refresh();
    await save();
    expect(row.links).toEqual([link("A"), link("C")]);
    expect(screen.getByRole("alert").dataset.state).toBe("conflict");
  });

  it("follows a clean refresh before editing", async () => {
    const { row, refresh, save } = await openLinks();
    refresh();
    expect(screen.getByRole("checkbox", { name: "C" })).toHaveProperty("checked", true);
    fireEvent.click(screen.getByRole("checkbox", { name: "B" }));
    await save();
    expect(row.links.map((l) => l.address).sort()).toEqual(["A", "B", "C"]);
  });

  it("refuses a save when the daemon switched accounts first", async () => {
    const { state, row, save } = await openLinks();
    fireEvent.click(screen.getByRole("checkbox", { name: "B" }));
    state.me = { sub: "two", handle: "two" };
    await save();
    expect(row.links).toEqual([link("A")]);
    expect(screen.getByRole("alert")).toBeTruthy();
  });
});

describe("who_is_listed", () => {
  async function open(row: ChatConvDTO) {
    const store = createAppStore();
    store.dispatch({ type: "chat_state", state: { on: true, org: "org", me: { sub: "a" }, conversations: [row] } });
    const remove = vi.fn(async () => ({ members: [] }));
    const client = {
      chatRemoveMember: remove,
      chatMembers: async () => ({ members: [{ sub: "a", name: "Alice" }, { sub: "b", name: "Bo" },
        { sub: "c", name: "Cy", member: false }] }),
      chatPeople: async () => ({ people: [] }),
      repos: async () => [{ repo_root: "/project", name: "project" }],
      chatCreate: async () => ({ conv: "dm_b", type: "dm" }),
    } as unknown as DaemonClient;
    const navigate = vi.fn();
    render(<StoreContext.Provider value={store}>
      <Members client={client} conv={row} onClose={vi.fn()} navigate={navigate} />
    </StoreContext.Provider>);
    const list = await screen.findByRole("list", { name: "Members" });
    return { navigate, list, remove };
  }

  it("lists a person who left under Former, with nothing to do to them, and messages a current one", async () => {
    const { navigate, list } = await open({ conv: "c", type: "channel", name: "search" });
    const former = screen.getByRole("list", { name: "Former" });
    expect(within(former).getAllByRole("listitem")).toHaveLength(1);
    expect(within(former).queryByRole("button")).toBeNull();
    expect(within(list).queryByText("Cy")).toBeNull();
    // Yourself: no Message, and no Remove (leaving is in the channel's header).
    expect(within(list).queryByRole("button", { name: "Remove Alice" })).toBeNull();
    expect(within(list).getAllByRole("button", { name: "Message" })).toHaveLength(1);
    await act(async () => { fireEvent.click(within(list).getByRole("button", { name: "Message" })); });
    expect(navigate).toHaveBeenCalledWith({ screen: "chat", conv: "dm_b" });
  });

  it("offers no add, remove or repository link in the company channel", async () => {
    await open({ conv: "c", type: "channel", name: "everyone", company: true });
    expect(screen.queryByRole("combobox")).toBeNull();
    expect(screen.queryByRole("button", { name: /^Remove/ })).toBeNull();
    expect(screen.queryByRole("region", { name: "Linked repositories" })).toBeNull();
  });
});

describe("stale_members", () => {
  const row = { conv: "c", type: "channel", version: 1, head: 3 };
  const account = (sub: string, conversation = row) => ({ on: true, org: "org", me: { sub, handle: sub }, conversations: [conversation] });

  it("opening_roster keeps a successful add when the initial read arrives last", async () => {
    const channel = { ...row, visibility: "private" as const };
    const state = account("a", channel);
    const original = [{ sub: "a", name: "Alice" }];
    const daemon = new FakeDaemon({ chat: { state, members: { c: [...original] }, messages: { c: [] },
      threads: {}, pending: [], people: [{ kind: "person", sub: "jon", name: "Jon" }] } });
    const client = daemon.client();
    let finish!: () => void;
    client.chatMembers = () => new Promise((resolve) => { finish = () => resolve({ members: original }); });
    const store = createAppStore();
    store.dispatch({ type: "chat_state", state: structuredClone(state) });
    render(<StoreContext.Provider value={store}>
      <Members client={client} conv={channel} onClose={vi.fn()} />
    </StoreContext.Provider>);
    await screen.findByRole("option", { name: "Jon" });
    fireEvent.change(screen.getByRole("combobox"), { target: { value: "person:jon" } });
    fireEvent.click(screen.getByRole("button", { name: "Add" }));
    fireEvent.click(screen.getByRole("button", { name: /Add 1 to/ }));
    await screen.findByRole("button", { name: "Remove Jon" });
    await act(async () => { finish(); });
    expect(screen.queryByRole("button", { name: "Remove Jon" })).toBeTruthy();
  });

  it("does not open the previous person's group after an account switch", async () => {
    const store = createAppStore();
    const dm = { ...row, type: "dm" };
    store.dispatch({ type: "chat_state", state: account("a", dm) });
    let resolve!: (value: ChatConvDTO) => void;
    const pending = new Promise<ChatConvDTO>((done) => { resolve = done; });
    const client = {
      chatMembers: async () => ({ members: [{ sub: "a" }, { sub: "b" }] }),
      chatPeople: async () => ({ people: [{ kind: "person", sub: "jon", name: "Jon" }] }),
      chatCreate: () => pending,
    } as unknown as DaemonClient;
    render(<StoreContext.Provider value={store}>
      <Members client={client} conv={dm} onClose={vi.fn()}
        onGroup={(made) => store.dispatch({ type: "chat_conv", conv: made.conv, row: made })} />
    </StoreContext.Provider>);
    await screen.findByRole("option", { name: "Jon" });
    fireEvent.change(screen.getByRole("combobox"), { target: { value: "person:jon" } });
    fireEvent.click(screen.getByRole("button", { name: "Add" }));
    fireEvent.click(screen.getByRole("button", { name: /Start a group/ }));
    act(() => store.dispatch({ type: "chat_state", state: account("b", dm) }));
    await act(async () => { resolve({ conv: "group", type: "dm" }); });
    expect(store.getState().chat.convs.group).toBeUndefined();
  });

  async function saving() {
    const store = createAppStore();
    store.dispatch({ type: "chat_state", state: account("a") });
    let resolve!: (value: ChatConvDTO) => void;
    let reject!: (error: DaemonError) => void;
    const pending = new Promise<ChatConvDTO>((yes, no) => { resolve = yes; reject = no; });
    const client = {
      chatMembers: async () => ({ members: [] }),
      chatPeople: async () => ({ people: [] }),
      repos: async () => [{ repo_root: "/project", name: "project" }],
      chatLinks: () => pending,
    } as unknown as DaemonClient;
    const sheet = () => <StoreContext.Provider value={store}>
      <Members client={client} conv={store.getState().chat.convs.c} onClose={vi.fn()} />
    </StoreContext.Provider>;
    const { unmount, rerender } = render(sheet());
    fireEvent.click(await screen.findByRole("checkbox"));
    fireEvent.click(screen.getByRole("button", { name: "Save links" }));
    const finish = async (conflict = false) => {
      const next = { conv: "c", version: 2, head: 3, links: [{ address: "project", repo_root: "/project" }] };
      await act(async () => {
        if (conflict) reject(Object.assign(new DaemonError("conflict", "", 409), { conversation: next }));
        else resolve(next);
      });
    };
    return { store, unmount, finish, refresh: () => rerender(sheet()), current: () => store.getState().chat.convs.c };
  }

  it("link_version locks the selection until a pending save settles", async () => {
    const { finish, refresh } = await saving();
    const box = screen.getByRole("checkbox") as HTMLInputElement;
    act(() => box.click());
    const pendingSelection = box.checked;
    await finish();
    refresh();
    expect(pendingSelection).toBe(true);
    expect(box.checked).toBe(true);
    act(() => box.click());
    expect(box.checked).toBe(false);
    expect(screen.getByRole("button", { name: "Save links" })).toHaveProperty("disabled", false);
  });

  it("drops a link conflict after another person opens the same channel", async () => {
    const { store, finish, current } = await saving();
    act(() => store.dispatch({ type: "chat_state", state: account("b") }));
    await finish(true);
    expect(current()).toEqual(row);
    expect(screen.queryByRole("alert")).toBeNull();
  });

  it("ignores a save after the sheet closes", async () => {
    const { unmount, finish, current } = await saving();
    unmount();
    await finish();
    expect(current()).toEqual(row);
  });

  it("does not restore a removed conversation", async () => {
    const { store, finish, current } = await saving();
    act(() => store.dispatch({ type: "chat_conv", conv: "c", row: null }));
    await finish();
    expect(current()).toBeUndefined();
  });

  it("keeps messages received while saving links", async () => {
    const { store, finish, current } = await saving();
    act(() => store.dispatch({ type: "chat_conv", conv: "c", row: { ...row, head: 4, mentions: 1 } }));
    await finish();
    expect(current()).toMatchObject({ version: 2, head: 4, mentions: 1, links: [{ address: "project" }] });
  });
});
