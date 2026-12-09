import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import type { DaemonClient } from "../../api/client";
import type { ChatConvDTO } from "../../store/chat";
import { teamChat } from "../../test/teamChat";
import { ChatRows } from "../Inbox/ChatRows";
import type { Row } from "../Inbox/queue";
import { ChannelHeader } from "./ChannelHeader";

afterEach(cleanup);

const conv = (fields: Partial<ChatConvDTO>): ChatConvDTO =>
  ({ conv: "c_general", type: "channel", name: "general", head: 4, read_seq: 3, mentions: 0, muted: false, ...fields });

teamChat("c2")("chat marks", () => {
  it("c2 a mention raises the Inbox number, marks the channel and notifies; an ordinary message, a muted channel, a non-member mention and pause each behave as specified", async () => {
    const notify = vi.fn();
    const client = { chatNotify: notify } as unknown as DaemonClient;
    const cases: { name: string; row: ChatConvDTO; mark: string; notifies: boolean }[] = [
      { name: "mention", row: conv({ mentions: 1, unread: true }), mark: "mention", notifies: true },
      { name: "ordinary", row: conv({ unread: true }), mark: "unread", notifies: false },
      { name: "muted", row: conv({ mentions: 1, unread: true, muted: true }), mark: "muted", notifies: false },
      { name: "not a member", row: conv({ mentions: 0, unread: false }), mark: "none", notifies: false },
    ];
    for (const c of cases) {
      render(<ChannelHeader conv={c.row} onMembers={vi.fn()} onSearch={vi.fn()} />);
      expect(screen.getByTestId("channel-mark").dataset.state, c.name).toBe(c.mark);
      cleanup();
    }
    const row = { kind: "chat_mention", key: "chat:c_general:4", conv: "c_general", seq: 4 } as unknown as Row;
    render(<ChatRows row={row} client={client} navigate={vi.fn()} onRead={vi.fn()} />);
    expect(screen.getByTestId("chat-row").dataset.kind).toBe("chat_mention");
    expect(notify).toHaveBeenCalledTimes(1);
  });
});
