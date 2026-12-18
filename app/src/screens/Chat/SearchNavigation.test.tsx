import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { DaemonClient } from "../../api/client";
import type { ChatHitDTO, ChatPageDTO, ChatPostDTO } from "../../store/chat";
import { ChannelView } from "./ChannelView";

/* Search navigation (UC-15): a hit opens its message where it lives, however far back, and a reply opens in
   its thread. Thread replies are numbered by thread_seq, so a reply's seq can equal a channel message's. */

const scrolled: Element[] = [];
const original = Element.prototype.scrollIntoView;
beforeEach(() => {
  scrolled.length = 0;
  Element.prototype.scrollIntoView = function (this: Element) { scrolled.push(this); };
});
afterEach(() => {
  cleanup();
  Element.prototype.scrollIntoView = original;
});

const said = (seq: number, text: string, extra: Partial<ChatPostDTO> = {}): ChatPostDTO =>
  ({ id: `m${seq}`, seq, at: 1765238400 + seq, by: { kind: "person", sub: "u_maya", device: "d_maya" }, text, kind: "message", ...extra });

/** The newest `limit` rows before `before` (or the newest of all), as the daemon's cache pages them. */
function pageOf(rows: ChatPostDTO[], query: { before?: number; after?: number; limit?: number }): ChatPageDTO {
  const limit = query.limit ?? 50;
  const kept = rows.filter((m) => m.seq < (query.before ?? Infinity) && m.seq > (query.after ?? 0));
  const shown = query.after !== undefined ? kept.slice(0, limit) : kept.slice(-limit);
  const head = rows[rows.length - 1]?.seq ?? 0;
  return { messages: shown, pending: [], more: !!shown.length && shown[0].seq > (rows[0]?.seq ?? 0), have: head, head, floor: 0 };
}

interface Fixture {
  channel: ChatPostDTO[];
  threads?: Record<number, ChatPostDTO[]>;
  hits?: ChatHitDTO[];
}

function fakeClient({ channel, threads = {}, hits = [] }: Fixture) {
  const client = {
    chatState: async () => ({ on: true, link: "live", org: "org_a", me: { sub: "usr_me", handle: "me" },
      conversations: ["c_a", "c_b"].map((conv) => ({ conv, type: "channel", name: conv.slice(2), head: channel.length })) }),
    chatMessages: async (_conv: string, query: { before?: number; after?: number; limit?: number } = {}) => pageOf(channel, query),
    chatThread: async (_conv: string, root: number, query: { before?: number; after?: number; limit?: number } = {}) =>
      pageOf(threads[root] ?? [], query),
    chatSearch: async () => ({ hits, source: "device" as const }),
    chatPeople: async () => ({ people: [] }),
    chatMembers: async () => ({ members: [] }),
    chatRead: async (conv: string, seq: number) => ({ conv, read_seq: seq, mentions: 0 }),
    onBus: () => () => undefined,
  };
  return client as unknown as DaemonClient;
}

const channelOf = (n: number, root?: { seq: number; replies: number }) =>
  Array.from({ length: n }, (_, i) => said(i + 1, `channel ${i + 1}`, root?.seq === i + 1 ? { replies: root.replies } : {}));
const repliesOf = (root: number, n: number) =>
  Array.from({ length: n }, (_, i) => said(i + 1, `reply ${i + 1}`, { root }));

const logs = () => ({ channel: screen.getByLabelText("Messages"), thread: screen.queryByLabelText("Replies") });
const rowIn = (log: HTMLElement | null, seq: number) => log?.querySelector(`[data-seq="${seq}"]`) ?? null;

/** Open the search bar, search, and pick the first result. */
async function pickHit() {
  fireEvent.click(await screen.findByRole("button", { name: "Search" }));
  const bar = await screen.findByTestId("search-bar");
  fireEvent.change(within(bar).getByLabelText("Search messages"), { target: { value: "x" } });
  const results = await within(bar).findByRole("list", { name: "Results" });
  fireEvent.click(within(results).getAllByRole("button")[0]);
}

describe("search_navigation", () => {
  it("search_navigation an older hit outside the newest page loads older rows until it is shown, then scrolls to it", async () => {
    const hit: ChatHitDTO = { conv: "c_a", seq: 5, root: null, snippet: "channel 5", at: 1765238405 };
    const client = fakeClient({ channel: channelOf(130), hits: [hit] });
    render(<ChannelView client={client} conv="c_a" navigate={vi.fn()} />);
    await screen.findByText("channel 130");
    expect(rowIn(logs().channel, 5)).toBeNull();                         // outside the latest page

    await pickHit();
    await waitFor(() => expect(rowIn(logs().channel, 5)).not.toBeNull());   // paged back through the hit
    await waitFor(() => expect(scrolled).toContain(rowIn(logs().channel, 5)));
  });

  it("search_navigation a reply hit opens its thread loaded through the reply, never the channel row sharing its seq", async () => {
    const hit: ChatHitDTO = { conv: "c_a", seq: 20, root: 55, snippet: "reply 20", at: 1765238420 };
    const navigate = vi.fn();
    const client = fakeClient({ channel: channelOf(60, { seq: 55, replies: 120 }), threads: { 55: repliesOf(55, 120) }, hits: [hit] });
    render(<ChannelView client={client} conv="c_a" navigate={navigate} />);
    await screen.findByText("channel 60");

    await pickHit();
    // The route carries the thread and the reply to show in it.
    expect(navigate).toHaveBeenCalledWith({ screen: "chat", conv: "c_a", thread: 55, at: 20 });
    const panel = await screen.findByTestId("thread-panel");
    await waitFor(() => expect(rowIn(within(panel).getByLabelText("Replies"), 20)).not.toBeNull());   // thread paged back to reply 20
    await waitFor(() => expect(scrolled).toContain(rowIn(within(panel).getByLabelText("Replies"), 20)));
    expect(scrolled).not.toContain(rowIn(logs().channel, 20));            // channel message 20 is another row
  });

  it("search_navigation a reply hit in another channel opens its thread there and scrolls the thread, not the channel list", async () => {
    const client = fakeClient({ channel: channelOf(60, { seq: 55, replies: 120 }), threads: { 55: repliesOf(55, 120) } });
    render(<ChannelView client={client} conv="c_b" thread={55} at={20} navigate={vi.fn()} />);
    const panel = await screen.findByTestId("thread-panel");

    await waitFor(() => expect(scrolled).toContain(rowIn(within(panel).getByLabelText("Replies"), 20)));
    expect(scrolled).not.toContain(rowIn(logs().channel, 20));
  });
});
