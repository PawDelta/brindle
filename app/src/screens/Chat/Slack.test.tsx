import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import type { DaemonClient } from "../../api/client";
import type { ChatConvDTO, ChatPostDTO } from "../../store/chat";
import { teamChat } from "../../test/teamChat";
import { ChannelHeader } from "./ChannelHeader";
import { MessageRow } from "./MessageRow";

afterEach(cleanup);

teamChat("b2")("Slack", () => {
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
});
