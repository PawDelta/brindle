import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { useState } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { DaemonClient } from "../../api/client";
import type { Route } from "../../routes";
import type { ChatHitDTO, ChatPageDTO, ChatPostDTO, ChatSearchFilters } from "../../store/chat";
import { ChannelView } from "./ChannelView";

/* Search navigation (UC-15): a hit opens its message where it lives, however far back, and a reply opens in
   its thread. Thread replies are numbered by thread_seq, so a reply's seq can equal a channel message's. */

const scrolled: Element[] = [];
const original = Element.prototype.scrollIntoView;
beforeEach(() => {
  scrolled.length = 0;
  vi.stubGlobal("innerWidth", 1280);   // wide enough for a thread beside the conversation
  Element.prototype.scrollIntoView = function (this: Element) { scrolled.push(this); };
});
afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  Element.prototype.scrollIntoView = original;
});

const said = (conv: string, seq: number, text: string, extra: Partial<ChatPostDTO> = {}): ChatPostDTO =>
  ({ id: `${conv}:${seq}`, seq, at: 1765238400 + seq, by: { kind: "person", sub: "u_maya", device: "d_maya" }, text: `${conv} ${text}`, kind: "message", ...extra });

type Query = { before?: number; after?: number; limit?: number };

/** The newest `limit` rows before `before` (or the newest of all), as the daemon's cache pages them. */
function pageOf(rows: ChatPostDTO[], query: Query): ChatPageDTO {
  const limit = query.limit ?? 50;
  const kept = rows.filter((m) => m.seq < (query.before ?? Infinity) && m.seq > (query.after ?? 0));
  const shown = query.after !== undefined ? kept.slice(0, limit) : kept.slice(-limit);
  const head = rows[rows.length - 1]?.seq ?? 0;
  return { messages: shown, pending: [], more: !!shown.length && shown[0].seq > (rows[0]?.seq ?? 0), have: head, head, floor: 0 };
}

/** Two channels with their own rows: channel `n` messages, and a thread of `replies` under message 55. */
function conversation(conv: string, n: number, replies: number) {
  return {
    floor: 0,
    channel: Array.from({ length: n }, (_, i) => said(conv, i + 1, `message ${i + 1}`, i + 1 === 55 ? { replies } : {})),
    thread: Array.from({ length: replies }, (_, i) => said(conv, i + 1, `reply ${i + 1}`, { root: 55 })),
  };
}

/** `hold`: the first older page of the channel answers only once this promise settles. */
function fakeClient(hit: ChatHitDTO, data: Record<string, ReturnType<typeof conversation>>, hold?: Promise<void>) {
  const older: string[] = [];                 // each older page asked for, by log
  let held = hold;
  let listener: ((event: { kind: string; payload: Record<string, unknown> }) => void) | null = null;
  const client = {
    docs: async () => ({ docs: [] }),
    chatChannelPlans: async () => ({ plans: [] }),
    chatState: async () => ({ on: true, link: "live", org: "org_a", me: { sub: "usr_me", handle: "me" },
      conversations: Object.keys(data).map((conv) => ({ conv, type: "channel", name: conv.slice(2), head: 130, floor: data[conv].floor })) }),
    chatMessages: async (conv: string, query: Query = {}) => {
      if (query.before) older.push(`${conv}:${query.before}`);
      if (query.before && held) {
        const wait = held;
        held = undefined;
        await wait;
      }
      return pageOf(data[conv].channel, query);
    },
    chatThread: async (conv: string, root: number, query: Query = {}) => {
      if (query.before) older.push(`${conv}:${root}:${query.before}`);
      return pageOf(data[conv].thread, query);
    },
    chatSearch: async () => ({ hits: [hit], source: "device" as const }),
    chatPeople: async () => ({ people: [] }),
    chatMembers: async () => ({ members: [] }),
    chatRead: async (conv: string, seq: number) => ({ conv, read_seq: seq, mentions: 0 }),
    onBus: (fn: typeof listener) => { listener = fn; return () => { listener = null; }; },
  };
  // A chat.changed for `conv` reaching its newest seq, as the daemon sends one when it caches new rows.
  const emit = (payload: Record<string, unknown>) => listener?.({ kind: "chat.changed", payload: { org: "org_a", ...payload } });
  const changed = (conv: string) => emit({ what: "message", conv, seq: data[conv].channel[data[conv].channel.length - 1].seq });
  return { client: client as unknown as DaemonClient, older, changed, emit };
}

/** The app's routing, in miniature: the route is state, `navigate` sets it, and the channel gets its parts. */
function Routed({ client, start }: { client: DaemonClient; start: string }) {
  const [route, setRoute] = useState<{ conv: string; thread?: number; at?: number }>({ conv: start });
  const navigate = (r: Route) => { if (r.screen === "chat") setRoute({ conv: r.conv, thread: r.thread, at: r.at }); };
  return <ChannelView client={client} conv={route.conv} thread={route.thread} at={route.at} navigate={navigate} />;
}

const channelLog = () => screen.getByLabelText("Messages");
const threadLog = () => within(screen.getByTestId("thread-panel")).getByLabelText("Replies");
const rowIn = (log: HTMLElement, seq: number) => log.querySelector(`[data-seq="${seq}"]`);

describe("search beside the channel name", () => {
  it("opens a conversation when the client has no channel plan feed", async () => {
    const { client } = fakeClient({ conv: "c_a", seq: 1, snippet: "matching result" }, { c_a: conversation("c_a", 1, 0) });
    delete (client as Partial<DaemonClient>).chatChannelPlans;
    render(<Routed client={client} start="c_a" />);
    expect(await screen.findByTestId("channel-header")).toBeTruthy();
  });

  it("leaves focus alone on open and lets the field find results, move focus and clear with Escape", async () => {
    const { client } = fakeClient({ conv: "c_a", seq: 1, snippet: "matching result" },
      { c_a: conversation("c_a", 1, 0) });
    const requests = vi.spyOn(client, "chatSearch");
    render(<Routed client={client} start="c_a" />);
    const header = within(await screen.findByTestId("channel-header"));
    const field = within(header.getByRole("search")).getByRole<HTMLInputElement>("searchbox");
    const composer = within(screen.getByTestId("composer")).getByRole("textbox");
    expect(document.activeElement).not.toBe(field);
    expect(screen.queryByTestId("search-drop")).toBeNull();
    expect(requests).not.toHaveBeenCalled();

    field.focus();
    fireEvent.change(field, { target: { value: "matching" } });
    const results = await screen.findByRole("list", { name: "Results" });
    const result = within(results).getByRole("button");
    expect(document.getElementById(field.getAttribute("aria-controls")!)).toBe(results);
    expect(result.tabIndex).toBe(0);
    expect(result.compareDocumentPosition(composer) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    fireEvent.keyDown(field, { key: "ArrowDown" });
    expect(document.activeElement).toBe(result);
    fireEvent.keyDown(result, { key: "ArrowUp" });
    expect(document.activeElement).toBe(field);

    fireEvent.click(header.getByRole("button", { name: "Filters" }));
    fireEvent.keyDown(field, { key: "Escape" });
    expect(screen.queryByRole("group", { name: "Filters" })).toBeNull();
    expect(field.value).toBe("matching");
    expect(results.contains(result)).toBe(true);
    fireEvent.keyDown(field, { key: "Escape" });
    expect(field.value).toBe("");
    expect(screen.queryByTestId("search-drop")).toBeNull();
  });

  it("keeps open conversations independent and discards results when switching with an answer in flight", async () => {
    const { client } = fakeClient({ conv: "c_a", seq: 1, snippet: "device match" },
      { c_a: conversation("c_a", 1, 0), c_b: conversation("c_b", 1, 0), c_c: conversation("c_c", 1, 0) });
    let answer!: (hits: ChatHitDTO[]) => void;
    const device = client.chatSearch;
    client.chatSearch = (q, filters, account) => filters?.server
      ? new Promise((resolve) => { answer = (hits) => resolve({ hits, source: "server" }); })
      : device(q, filters, account);
    const navigate = vi.fn();
    const pair = (conv: string) => <>
      <ChannelView client={client} conv={conv} navigate={navigate} />
      <ChannelView client={client} conv="c_b" navigate={navigate} />
    </>;
    const { rerender } = render(pair("c_a"));
    const first = within(await screen.findByRole("region", { name: "#a" })).getByRole("searchbox");
    const other = within(await screen.findByRole("region", { name: "#b" }));
    vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] });
    await act(async () => { fireEvent.change(first, { target: { value: "match" } }); });
    expect(screen.getByTestId("search-snippet").textContent).toBe("device match");
    expect(other.getByRole<HTMLInputElement>("searchbox").value).toBe("");
    expect(other.queryByRole("list", { name: "Results" })).toBeNull();
    await act(async () => { vi.advanceTimersByTime(1000); });
    expect(answer).toBeDefined();

    rerender(pair("c_c"));
    const second = within(screen.getByRole("region", { name: "#c" })).getByRole<HTMLInputElement>("searchbox");
    expect(second.value).toBe("");
    expect(screen.queryByRole("list", { name: "Results" })).toBeNull();
    await act(async () => { answer([{ conv: "c_a", seq: 1, snippet: "late match" }]); });
    expect(second.value).toBe("");
    expect(screen.queryByRole("list", { name: "Results" })).toBeNull();
  });
});

/** Search and keep the results list for picking again. `all` picks Everywhere in the Where menu. */
async function search(all = false) {
  const bar = await screen.findByTestId("search-bar");
  if (all) {
    fireEvent.click(within(bar).getByRole("button", { name: "Filters" }));
    fireEvent.click(await screen.findByRole("button", { name: /^Where:/ }));
    fireEvent.click(await screen.findByRole("menuitemradio", { name: "Everywhere" }));
    fireEvent.click(within(bar).getByRole("button", { name: "Filters" }));
  }
  fireEvent.change(within(bar).getByLabelText("Search messages"), { target: { value: "x" } });
  return within(await screen.findByRole("list", { name: "Results" }));
}

describe("search_navigation", () => {
  it("unresolved_read waits for the older hit before tracking the end of the new channel", async () => {
    vi.spyOn(document, "hasFocus").mockReturnValue(true);
    vi.spyOn(Element.prototype, "scrollHeight", "get").mockReturnValue(1000);
    let release!: () => void;
    const page = new Promise<void>((done) => { release = done; });
    const { client, older } = fakeClient({ conv: "c_b", seq: 5, snippet: "message 5" },
      { c_a: conversation("c_a", 1, 0), c_b: conversation("c_b", 130, 0) }, page);
    let read = 0;
    client.chatRead = async (conv, seq) => {
      if (conv === "c_b") read = seq;
      return { conv, read_seq: seq, mentions: 0 };
    };
    render(<Routed client={client} start="c_a" />);
    await screen.findByText("c_a message 1");
    const results = await search(true);
    await act(async () => { fireEvent.click(results.getAllByRole("button")[0]); });
    expect(older).toHaveLength(1);
    const log = channelLog();
    expect.soft(read).toBe(0);
    expect.soft(log.scrollTop).toBe(0);
    fireEvent.scroll(log, { target: { scrollTop: 1000 } });
    expect(read).toBe(0);

    log.scrollTop = 0;
    await act(async () => { release(); });
    expect(scrolled).toContain(rowIn(log, 5));
    expect(read).toBe(0);
    await act(async () => { fireEvent.scroll(log, { target: { scrollTop: 1000 } }); });
    expect(read).toBe(130);
  });

  it("filters open: the icon opens the four menus, a pick narrows the search request, and with the row closed the filter in use stays until removed", async () => {
    const requests: ChatSearchFilters[] = [];
    const { client } = fakeClient({ conv: "c_a", seq: 1, snippet: "message 1" }, { c_a: conversation("c_a", 2, 0) });
    client.chatSearch = async (_q, filters = {}) => {
      requests.push(filters);
      return { hits: [{ conv: "c_a", seq: 1, snippet: "message 1" }], source: "device" };
    };
    render(<Routed client={client} start="c_a" />);
    await screen.findByText("c_a message 2");
    const bar = await screen.findByTestId("search-bar");
    fireEvent.change(within(bar).getByLabelText("Search messages"), { target: { value: "x" } });
    await screen.findByRole("list", { name: "Results" });

    fireEvent.click(within(bar).getByRole("button", { name: "Filters" }));
    const row = screen.getByRole("group", { name: "Filters" });
    for (const name of ["Where", "From", "When", "Threads"]) {
      expect(within(row).getByRole("button", { name: new RegExp(`^${name}:`) })).toBeTruthy();
    }
    fireEvent.click(within(row).getByRole("button", { name: /^When:/ }));
    fireEvent.click(await screen.findByRole("menuitemradio", { name: "Past week" }));
    await waitFor(() => expect(requests.at(-1)?.after).toBeDefined());

    fireEvent.click(within(bar).getByRole("button", { name: "Filters" }));
    expect(screen.queryByRole("group", { name: "Filters" })).toBeNull();
    expect(screen.getByTestId("search-filter-on")).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: /^Remove filter:/ }));
    await waitFor(() => expect(requests.at(-1)?.after).toBeUndefined());
    expect(screen.queryByTestId("search-filter-on")).toBeNull();
  });

  it("marks the searched words as text, whatever regex or HTML characters the query and the message hold", async () => {
    const hit = { conv: "c_a", seq: 1, snippet: "a.c is not abc: <img src=x> café" };
    const { client } = fakeClient(hit, { c_a: conversation("c_a", 1, 0) });
    render(<Routed client={client} start="c_a" />);
    await screen.findByText("c_a message 1");
    const bar = within(await screen.findByTestId("search-bar"));
    fireEvent.change(bar.getByLabelText("Search messages"), { target: { value: "(a.c)+ [CAFE <b" } });
    const snippet = await screen.findByTestId("search-snippet");
    expect([...snippet.querySelectorAll("mark")].map((m) => m.textContent)).toEqual(["a", "c", "café"]);
    expect(snippet.textContent).toBe(hit.snippet);
    expect([...snippet.querySelectorAll("*")].map((e) => e.tagName)).toEqual(["MARK", "MARK", "MARK"]);
    expect(screen.getByTestId("search-count").dataset.count).toBe("1");
  });

  it("search_actor keeps a same-org daemon switch out of the rendered search and directory", async () => {
    const hit = { conv: "c_a", seq: 1, snippet: "B private result" };
    const { client } = fakeClient(hit, { c_a: conversation("c_a", 1, 0) });
    // chatState verified usr_me. By the first directory read the daemon serves usr_b.
    const check = (expected?: { org: string; sub: string }) => {
      if (expected && (expected.org !== "org_a" || expected.sub !== "usr_b")) throw new Error("account_changed");
    };
    client.chatSearch = async (_q, _filters, account) => {
      check(account);
      return { hits: [hit], source: "device" };
    };
    client.chatPeople = async (_q, _conv, account) => {
      check(account);
      return { people: [{ kind: "person", sub: "u_maya", name: "B directory" }] };
    };
    client.chatMembers = async (_conv, account) => {
      check(account);
      return { members: [{ sub: "u_maya", name: "B member" }] };
    };
    render(<Routed client={client} start="c_a" />);
    await screen.findByText("c_a message 1");
    const bar = screen.getByTestId("search-bar");
    await act(async () => { fireEvent.change(within(bar).getByLabelText("Search messages"), { target: { value: "x" } }); });
    await act(async () => { fireEvent.click(within(bar).getByRole("button", { name: "Filters" })); });
    fireEvent.click(screen.getByRole("button", { name: /^From:/ }));
    const drop = screen.getByTestId("search-drop");
    expect.soft(drop.textContent).not.toContain(hit.snippet);
    expect.soft(drop.textContent).not.toContain("B directory");
    expect.soft(channelLog().textContent).not.toMatch(/B member|B directory/);
    expect(drop.querySelector('[data-state="failed"]')).toBeTruthy();
  });

  it("filters completed results against channel loss and retention even when search still returns them", async () => {
    const data: Record<string, ReturnType<typeof conversation>> = { c_a: conversation("c_a", 2, 0), c_b: conversation("c_b", 2, 0) };
    const hit = { conv: "c_b", seq: 1, snippet: "private result", by: { kind: "brindle" as const } };
    const { client, emit } = fakeClient(hit, data);
    const expired = { conv: "c_a", seq: 2, root: 1, snippet: "expired reply" };
    const kept = { conv: "c_a", seq: 1, root: 2, snippet: "kept reply" };
    client.chatSearch = async () => ({ hits: [hit, expired, kept], source: "device" });
    render(<Routed client={client} start="c_a" />);
    await screen.findByText("c_a message 2");
    const results = await search(true);
    expect(results.getByText(hit.snippet)).toBeTruthy();
    expect(results.getByText(expired.snippet)).toBeTruthy();
    expect(results.getAllByTestId("ai-badge")).toHaveLength(1);     // @brindle's hit, not the two without it
    delete data.c_b;
    data.c_a.floor = 2;
    await act(async () => { emit({ what: "conversation", conv: "c_b" }); });
    expect(screen.queryByText(hit.snippet)).toBeNull();
    expect(screen.queryByText(expired.snippet)).toBeNull();
    expect(screen.getByText(kept.snippet)).toBeTruthy();
  });

  it("hides deleted snippets while refreshing and rejects a delayed answer after offline retention", async () => {
    const hit = { conv: "c_b", seq: 1, snippet: "deleted result" };
    const { client, changed, emit } = fakeClient(hit, { c_a: conversation("c_a", 2, 0), c_b: conversation("c_b", 2, 0) });
    render(<Routed client={client} start="c_a" />);
    await screen.findByText("c_a message 2");
    const results = await search(true);
    expect(results.getByText(hit.snippet)).toBeTruthy();
    let release!: () => void;
    client.chatSearch = async () => {
      await new Promise<void>((done) => { release = done; });
      return { hits: [{ ...hit, snippet: "expired result" }], source: "device" };
    };
    await act(async () => { changed("c_b"); });
    expect(screen.queryByText(hit.snippet)).toBeNull();
    client.chatSearch = async () => ({ hits: [{ ...hit, seq: 2, snippet: "current result" }], source: "device" });
    await act(async () => { emit({ what: "message" }); });
    expect(screen.getByText("current result")).toBeTruthy();
    await act(async () => { release(); });
    expect(screen.queryByText("expired result")).toBeNull();
    expect(screen.getByText("current result")).toBeTruthy();
  });

  it("search_navigation an older hit loads older rows until shown and scrolls to it, again each time it is picked", async () => {
    let release!: () => void;
    const page = new Promise<void>((done) => { release = done; });
    const { client, older } = fakeClient({ conv: "c_a", seq: 5, root: null, snippet: "message 5", at: 1765238405 },
      { c_a: conversation("c_a", 130, 0) }, page);
    render(<Routed client={client} start="c_a" />);
    await screen.findByText("c_a message 130");
    expect(rowIn(channelLog(), 5)).toBeNull();                              // outside the latest page

    const results = await search();
    fireEvent.click(results.getAllByRole("button")[0]);
    await waitFor(() => expect(older).toHaveLength(1));                       // the first older page is out, held
    fireEvent.click(results.getAllByRole("button")[0]);                       // the same pick while it is pending
    await act(async () => { await Promise.resolve(); });
    expect(older).toHaveLength(1);                                            // no second read for the same page
    release();
    await waitFor(() => expect(scrolled).toContain(rowIn(channelLog(), 5)));  // paged back through the hit
    expect(new Set(older).size).toBe(older.length);                           // and no page was asked for twice
    // The hit is marked until its highlight has played.
    const lit = () => channelLog().querySelectorAll("[data-lit]");
    expect([...lit()]).toEqual([rowIn(channelLog(), 5)!.closest("[data-message-entry]")]);
    act(() => { lit()[0].dispatchEvent(new Event("animationend", { bubbles: true })); });
    act(() => { lit()[0]?.dispatchEvent(new Event("webkitAnimationEnd", { bubbles: true })); });
    expect(lit()).toHaveLength(0);

    // Scrolled away, the same result picked again brings it back, without asking for the pages again.
    const reads = older.length;
    scrolled.length = 0;
    fireEvent.click(results.getAllByRole("button")[0]);
    await waitFor(() => expect(scrolled).toContain(rowIn(channelLog(), 5)));
    expect(older).toHaveLength(reads);
  });

  it("search_navigation a hit in the gap a burst left after paged-back history is read in and scrolled to", async () => {
    const data = { c_a: conversation("c_a", 100, 0) };
    const { client, changed } = fakeClient({ conv: "c_a", seq: 300, root: null, snippet: "message 300", at: 1765238700 }, data);
    render(<Routed client={client} start="c_a" />);
    await screen.findByText("c_a message 100");
    fireEvent.click(screen.getByRole("button", { name: "Show older messages" }));
    await screen.findByText("c_a message 1");
    // More posts than a window holds arrive at once: the newest page shows after the history, a gap between.
    data.c_a.channel.push(...Array.from({ length: 600 }, (_, i) => said("c_a", 101 + i, `message ${101 + i}`)));
    await act(async () => { changed("c_a"); });
    await screen.findByText("c_a message 700");
    expect(rowIn(channelLog(), 300)).toBeNull();
    expect(screen.getByTestId("message-gap")).toBeTruthy();

    const results = await search();
    fireEvent.click(results.getAllByRole("button")[0]);
    await waitFor(() => expect(rowIn(channelLog(), 300)).not.toBeNull());
    await waitFor(() => expect(scrolled).toContain(rowIn(channelLog(), 300)));
  });

  it("search_navigation a reply hit opens its thread loaded through the reply, never the channel row sharing its seq", async () => {
    const { client, older } = fakeClient({ conv: "c_a", seq: 20, root: 55, snippet: "reply 20", at: 1765238420 },
      { c_a: conversation("c_a", 60, 120) });
    render(<Routed client={client} start="c_a" />);
    await screen.findByText("c_a message 60");

    const results = await search();
    fireEvent.click(results.getAllByRole("button")[0]);
    await screen.findByTestId("thread-panel");
    await waitFor(() => expect(scrolled).toContain(rowIn(threadLog(), 20)));   // the thread paged back to reply 20
    expect(scrolled).not.toContain(rowIn(channelLog(), 20));                    // channel message 20 is another row

    const reads = older.length;
    scrolled.length = 0;
    fireEvent.click(results.getAllByRole("button")[0]);
    await waitFor(() => expect(scrolled).toContain(rowIn(threadLog(), 20)));
    expect(scrolled).not.toContain(rowIn(channelLog(), 20));
    expect(older).toHaveLength(reads);
  });

  it("search_navigation a reply hit in another channel opens its thread there and scrolls the thread, not that channel's list", async () => {
    // Channel row 65 is already visible. Both parent 55 and reply 65 need older pages in their own logs.
    const { client } = fakeClient({ conv: "c_b", seq: 65, root: 55, snippet: "reply 65", at: 1765238465 },
      { c_a: conversation("c_a", 60, 3), c_b: conversation("c_b", 110, 120) });
    render(<Routed client={client} start="c_a" />);
    await screen.findByText("c_a message 60");

    const results = await search();
    fireEvent.click(results.getAllByRole("button")[0]);
    await screen.findByText("c_b message 110");
    const panel = await screen.findByTestId("thread-panel");
    await waitFor(() => expect(scrolled).toContain(rowIn(threadLog(), 65)));
    expect(threadLog().textContent).toContain("c_b reply 65");
    await within(panel).findByText("c_b message 55", { selector: "p" });
    expect(rowIn(channelLog(), 65)).not.toBeNull();
    expect(scrolled).not.toContain(rowIn(channelLog(), 65));
    expect(scrolled).not.toContain(rowIn(channelLog(), 55));
  });

  it("search_fuller shows the device's hits at once, then the team server's fuller answer; a newer answer is kept when an older one arrives late", async () => {
    type Ask = { q: string; answer(hits: ChatHitDTO[]): void };
    const asks: Ask[] = [];
    const loaded = new Map<string, ChatHitDTO[]>();
    const { client, emit } = fakeClient({ conv: "c_a", seq: 1, snippet: "message 1" }, { c_a: conversation("c_a", 2, 0) });
    client.chatSearch = (q, filters = {}) => {
      if (!filters.server) return Promise.resolve({ hits: loaded.get(q) ?? [{ conv: "c_a", seq: 1, snippet: `device ${q}` }], source: "device" as const });
      return new Promise((resolve) => {
        asks.push({ q, answer: (hits) => {
          loaded.set(q, hits);
          resolve({ hits, source: "server" });
        } });
      });
    };
    render(<Routed client={client} start="c_a" />);
    await screen.findByText("c_a message 2");
    const bar = await screen.findByTestId("search-bar");
    vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] });
    const type = (value: string) => fireEvent.change(within(bar).getByLabelText("Search messages"), { target: { value } });
    const flush = () => act(async () => { await Promise.resolve(); await Promise.resolve(); });
    // Past the typing pause: the server is asked for the query in flight.
    const pause = () => act(async () => { vi.advanceTimersByTime(1000); });
    const pick = (q: string) => asks.find((a) => a.q === q)!;
    // The snippets' searched words sit in marks, so read the results' text as a whole.
    const shows = (text: string) => screen.queryByTestId("search-drop")?.textContent?.includes(text) ?? false;

    type("x");
    await flush();
    expect(shows("device x")).toBe(true);
    await pause();
    expect(asks.map((a) => a.q)).toEqual(["x"]);

    // A message event while the fuller answer is on its way refreshes the device's hits only: no second ask.
    await act(async () => { emit({ what: "message", conv: "c_a", seq: 2 }); });
    await flush();
    await pause();
    expect(asks.map((a) => a.q)).toEqual(["x"]);
    await act(async () => { pick("x").answer([{ conv: "c_a", seq: 2, snippet: "fuller x" }]); });
    await flush();
    expect(shows("fuller x")).toBe(true);
    expect(shows("device x")).toBe(false);

    // The query changes: its server answer is asked after the pause. The newer one arrives first, then the older
    // one for the query before it: the older must not replace the newer.
    type("xy");
    await flush();
    await pause();
    type("xz");
    await flush();
    await pause();
    await act(async () => { pick("xz").answer([{ conv: "c_a", seq: 2, snippet: "fuller xz" }]); });
    await flush();
    expect(shows("fuller xz")).toBe(true);
    await act(async () => { pick("xy").answer([{ conv: "c_a", seq: 2, snippet: "stale xy" }]); });
    await flush();
    expect(shows("stale xy")).toBe(false);
    expect(shows("fuller xz")).toBe(true);
  });

  it("search_fuller a retention sweep drops a fuller answer in flight and one already shown, so a deleted snippet never stays", async () => {
    type Ask = { q: string; answer(hits: ChatHitDTO[]): void };
    const asks: Ask[] = [];
    const { client, emit } = fakeClient({ conv: "c_a", seq: 1, snippet: "message 1" }, { c_a: conversation("c_a", 2, 0) });
    client.chatSearch = (q, filters = {}) => {
      if (!filters.server) return Promise.resolve({ hits: [{ conv: "c_a", seq: 1, snippet: `device ${q}` }], source: "device" as const });
      return new Promise((resolve) => {
        asks.push({ q, answer: (hits) => resolve({ hits, source: "server" as const }) });
      });
    };
    render(<Routed client={client} start="c_a" />);
    await screen.findByText("c_a message 2");
    const bar = await screen.findByTestId("search-bar");
    vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] });
    const flush = () => act(async () => { await Promise.resolve(); await Promise.resolve(); });
    const pause = () => act(async () => { vi.advanceTimersByTime(1000); });
    const shows = (text: string) => screen.queryByTestId("search-drop")?.textContent?.includes(text) ?? false;
    const sweep = async () => { await act(async () => { emit({ what: "message" }); }); await flush(); };

    fireEvent.change(within(bar).getByLabelText("Search messages"), { target: { value: "xy" } });
    await flush();
    await pause();
    expect(asks).toHaveLength(1);                      // asked before the sweep, still in flight
    await sweep();                                     // the sweep lands while it is on its way
    await pause();
    expect(asks).toHaveLength(2);                      // asked again, for the cache as swept
    await act(async () => { asks[0].answer([{ conv: "c_a", seq: 2, snippet: "pre-sweep xy" }]); });
    await flush();
    expect(shows("pre-sweep xy")).toBe(false);         // a pre-sweep answer arriving late is dropped
    await act(async () => { asks[1].answer([{ conv: "c_a", seq: 2, snippet: "fresh xy deleted" }]); });
    await flush();
    expect(shows("fresh xy deleted")).toBe(true);

    await sweep();                                     // a second sweep drops the answer already shown
    expect(shows("fresh xy deleted")).toBe(false);
    expect(shows("device xy")).toBe(true);
  });

  it("search_fuller removes a deleted hit whether the event follows or precedes the server answer, shows what a partial answer loaded, and says when a refresh fails", async () => {
    const deleted: ChatHitDTO = { conv: "c_a", seq: 2, snippet: "deleted match" };
    const kept: ChatHitDTO = { conv: "c_a", seq: 1, snippet: "kept match" };
    const data = { c_a: conversation("c_a", 2, 0) };
    const { client, emit } = fakeClient(kept, data);
    const answers: (() => void)[] = [];
    let cached = [deleted];
    let source: "server" | "device" = "server";
    let broken = false;
    client.chatSearch = (_q, filters) => {
      if (!filters?.server && broken) return Promise.reject(new Error("no answer"));
      if (!filters?.server) return Promise.resolve({ hits: cached, source: "device" });
      return new Promise((resolve) => {
        const hits = [...cached, kept];
        answers.push(() => {
          if (!cached.includes(kept)) cached = [...cached, kept];
          resolve({ hits, source });
        });
      });
    };
    render(<Routed client={client} start="c_a" />);
    await screen.findByText("c_a message 2");
    const field = screen.getByRole("searchbox");
    vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] });
    const snippets = () => screen.queryAllByTestId("search-snippet").map((row) => row.textContent);
    const remove = () => act(async () => {
      cached = cached.filter((hit) => hit !== deleted);
      emit({ what: "message", conv: "c_a", seq: deleted.seq });
    });

    await act(async () => { fireEvent.change(field, { target: { value: "match" } }); });
    await act(async () => { vi.advanceTimersByTime(1000); });
    await act(async () => { answers[0](); });
    expect(snippets()).toEqual([deleted.snippet, kept.snippet]);
    await remove();
    expect.soft(snippets()).toEqual([kept.snippet]);

    cached = [deleted];
    await act(async () => { fireEvent.change(field, { target: { value: "mat" } }); });
    await act(async () => { vi.advanceTimersByTime(1000); });
    expect(snippets()).toEqual([deleted.snippet]);
    await remove();
    expect.soft(snippets()).toEqual([]);
    await act(async () => { answers[1](); });
    expect.soft(snippets()).toEqual([kept.snippet]);
    await act(async () => { vi.advanceTimersByTime(1000); });
    expect(answers).toHaveLength(2);

    // A search the server could only partly answer still shows the replies it did load, with no event to say so.
    cached = [];
    source = "device";
    await act(async () => { fireEvent.change(field, { target: { value: "ma" } }); });
    await act(async () => { vi.advanceTimersByTime(1000); });
    expect(snippets()).toEqual([]);
    expect(screen.getByRole("list", { name: "Results" }).dataset.state).toBe("searching");
    await act(async () => { answers[2](); });
    expect.soft(snippets()).toEqual([kept.snippet]);

    // The refresh an event asks for fails after the server answered: said so, never a blank panel.
    source = "server";
    await act(async () => { fireEvent.change(field, { target: { value: "m" } }); });
    await act(async () => { vi.advanceTimersByTime(1000); });
    await act(async () => { answers[3](); });
    expect(screen.queryByRole("alert")).toBeNull();
    broken = true;
    await remove();
    expect.soft(snippets()).toEqual([]);
    expect.soft(within(screen.getByTestId("search-drop")).getByRole("alert").dataset.state).toBe("failed");
  });

  it("search_filter_menu keeps an outline filter menu inside its conversation section, when that is narrower than its clipping pane and when it narrows", async () => {
    const watchers: { target: Element; notify(): void }[] = [];
    vi.stubGlobal("ResizeObserver", class {
      constructor(private callback: () => void) {}
      observe(target: Element) { watchers.push({ target, notify: () => this.callback() }); }
      unobserve() {}
      disconnect() {}
    });
    const { client } = fakeClient({ conv: "c_a", seq: 1, snippet: "message 1" }, { c_a: conversation("c_a", 2, 0) });
    render(<Routed client={client} start="c_a" />);
    await screen.findByText("c_a message 2");
    const bar = await screen.findByTestId("search-bar");
    fireEvent.change(within(bar).getByLabelText("Search messages"), { target: { value: "x" } });
    await screen.findByRole("list", { name: "Results" });
    fireEvent.click(within(bar).getByRole("button", { name: "Filters" }));

    // The conversation section ends at 500px; its clipping pane is wider (0 to 1000px). The When chip sits at 430px.
    const section = bar.closest("section")!;
    const pane = section.parentElement!;
    pane.style.overflow = "hidden";
    const box = (left: number, right: number) => ({ left, right, top: 0, bottom: 800, width: right - left, height: 800, x: left, y: 0, toJSON() { return this; } }) as DOMRect;
    vi.spyOn(pane, "getBoundingClientRect").mockReturnValue(box(0, 1000));
    const sectionBox = vi.spyOn(section, "getBoundingClientRect").mockReturnValue(box(100, 500));
    const chip = within(section).getByRole("button", { name: /^When:/ });
    const chipBox = vi.spyOn(chip, "getBoundingClientRect").mockReturnValue(box(430, 470));
    fireEvent.click(chip);

    const menu = await within(section).findByRole("menu", { name: "When" });
    const inside = (chipLeft: number, right: number) => {
      const at = chipLeft + parseFloat(menu.style.left);
      expect(at).toBeGreaterThanOrEqual(100 + 8);
      expect(at + parseFloat(menu.style.width)).toBeLessThanOrEqual(right - 8);
    };
    inside(430, 500);

    // The Plans panel opens beside it: the section ends at 300px and the chip has wrapped under the others.
    sectionBox.mockReturnValue(box(100, 300));
    chipBox.mockReturnValue(box(110, 150));
    act(() => watchers.filter((w) => w.target === section).forEach((w) => w.notify()));
    inside(110, 300);
  });
});
