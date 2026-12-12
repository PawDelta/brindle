import { render, screen, waitFor } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { FakeDaemon } from "../test/fakeDaemon";
import { connectDaemon, inTestContext } from "../test/harness";
import { REPO, root } from "../test/fixtures";
import { SessionContext } from "./SessionContext";

describe("SessionContext chat tag", () => {
  it("shows the session's tag as the server kept it before any rename (F-settings-off-7)", async () => {
    const session = { id: "sup1", workspace_id: "proj", profile: "supervisor", status: "idle", mode: "interactive", created_at: 0, goal: "Ship ls --json" };
    const daemon = new FakeDaemon({
      repos: [{ repo_root: REPO, name: "proj" }],
      workspaces: [root],
      sessions: [session],
      chat: {
        state: { on: true, link: "live", org: "o_acme", me: { sub: "u_me", handle: "me" }, conversations: [] },
        messages: {}, threads: {}, pending: [], members: {}, people: [],
        sessions: { sup1: { root_id: "sup1", tag: "cache2" } },
      },
    });
    const client = daemon.client();
    const { store } = connectDaemon(daemon, client);
    store.dispatch({ type: "chat_state", state: { on: true, link: "live", org: "o_acme", me: { sub: "u_me", handle: "me" }, conversations: [] } });
    render(inTestContext(
      <SessionContext session={{ root: "sup1", repo: REPO }} route={{ screen: "session", root: "sup1", repo: REPO }} navigate={() => {}} refresh={async () => {}} />,
      { client, store },
      { daemon: true, sessions: true },
    ));
    await waitFor(() => expect(screen.getByRole("button", { name: "Rename chat tag" }).textContent).toContain("cache2"));
  });
});
