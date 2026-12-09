import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import type { DaemonClient } from "../../api/client";
import type { ChatPostDTO, ChatPageDTO } from "../../store/chat";
import { teamChat } from "../../test/teamChat";
import { ChannelView } from "./ChannelView";

afterEach(cleanup);

const message = (seq: number, text: string, extra: Partial<ChatPostDTO> = {}): ChatPostDTO =>
  ({ id: `m${seq}`, seq, at: 1765238400 + seq, by: { kind: "person", sub: "usr_maya", handle: "maya" }, text, kind: "message", ...extra });

/** A daemon with one channel whose messages a test adds to, and the bus listener the screen registers. */
function fakeChat(messages: ChatPostDTO[]) {
  let listener: ((event: { kind: string; payload: Record<string, unknown> }) => void) | null = null;
  const reads: string[] = [];
  const client = {
    chatState: async () => ({ on: true, link: "live", org: "org_a", me: { sub: "usr_me", handle: "me" },
                              conversations: [{ conv: "c_general", type: "channel", name: "general", head: messages.length }] }),
    chatMessages: async (conv: string, query: { after?: number } = {}): Promise<ChatPageDTO> => {
      reads.push(`${conv}:${query.after ?? 0}`);
      return { messages: messages.filter((m) => m.seq > (query.after ?? 0) && !m.root), pending: [], more: false,
               have: messages.length, head: messages.length, floor: 0 };
    },
    chatThread: async (_conv: string, root: number): Promise<ChatPageDTO> =>
      ({ messages: messages.filter((m) => m.root === root), pending: [], more: false }),
    onBus: (fn: typeof listener) => { listener = fn; return () => { listener = null; }; },
  };
  const emit = (payload: Record<string, unknown>) => listener?.({ kind: "chat.changed", payload });
  return { client: client as unknown as DaemonClient, emit, reads };
}

teamChat("c1")("Chat", () => {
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

  it("c1 a reply opens in the thread panel", async () => {
    const { client } = fakeChat([message(1, "the question", { replies: 1 }), message(2, "the answer", { root: 1 })]);
    render(<ChannelView client={client} conv="c_general" navigate={vi.fn()} />);
    fireEvent.click(await screen.findByTestId("reply-box"));
    const panel = await screen.findByTestId("thread-panel");
    expect(panel.textContent).toContain("the answer");
  });
});
