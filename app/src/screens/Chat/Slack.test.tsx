import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { ChatSlackState, DaemonClient } from "../../api/client";
import type { ChatConvDTO, ChatPostDTO } from "../../store/chat";
import { createAppStore } from "../../store/store";
import { StoreContext } from "../../store/useStore";
import { SlackCard, type SlackClient } from "../Settings/Integrations";
import { ChannelHeader } from "./ChannelHeader";
import { MessageRow } from "./MessageRow";

afterEach(cleanup);

describe("Slack", () => {
  it("b2 linking a channel marks its header and a message from Slack shows under the person's name tagged via Slack", () => {
    const linked: ChatConvDTO = { conv: "c_general", type: "channel", name: "general", slack: true };
    render(<ChannelHeader conv={linked} onMembers={vi.fn()} onSearch={vi.fn()} />);
    expect(screen.getByTestId("slack-mark")).toBeTruthy();
    cleanup();

    const fromSlack: ChatPostDTO = {
      seq: 5, text: "deploying now", kind: "message", via: "slack",
      by: { kind: "person", sub: "usr_maya", handle: "maya", name: "Maya" },
    };
    render(<MessageRow message={fromSlack} me="usr_me" client={{} as DaemonClient} navigate={vi.fn()} />);
    expect(screen.getByText("Maya")).toBeTruthy();
    expect(screen.getByTestId("via-slack")).toBeTruthy();
  });

  it("b2 unlinking a channel clears its mark", async () => {
    let general: ChatConvDTO = { conv: "c_general", type: "channel", visibility: "open", name: "general", slack: true,
      slack_channel: { id: "C0123ABCD", name: "eng" } };
    const slack: ChatSlackState = { connected: true, team: { id: "T1", name: "acme" }, user_linked: false };
    const client = {
      chatState: vi.fn(async () => ({ on: true, org: "o1", me: { sub: "usr_a" }, settings: { slack: true }, conversations: [general] })),
      chatSlack: vi.fn(async () => slack),
      chatSlackUnlink: vi.fn(async (conv: string) => {
        general = { ...general, conv, slack: false, slack_channel: null };
        return general;
      }),
    } as unknown as SlackClient;
    const store = createAppStore();
    store.dispatch({ type: "chat_state", state: await client.chatState() });
    render(<StoreContext.Provider value={store}><SlackCard client={client} open={vi.fn()} admin /></StoreContext.Provider>);

    fireEvent.click(await screen.findByRole("button", { name: "Unlink…" }));
    fireEvent.click(screen.getByRole("button", { name: "Unlink" }));          // confirmed in place
    await waitFor(() => expect(document.querySelector("[data-slack-link]")).toBeNull());
    expect(general.slack).toBe(false);
    cleanup();

    render(<ChannelHeader conv={general} onMembers={vi.fn()} onSearch={vi.fn()} />);   // the channel as unlinked
    expect(screen.queryByTestId("slack-mark")).toBeNull();
  });
});
