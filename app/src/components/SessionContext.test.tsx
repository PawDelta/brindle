import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";
import type { ChatSessionDTO } from "../store/chat";
import { FakeDaemon } from "../test/fakeDaemon";
import { connectDaemon, inTestContext } from "../test/harness";
import { REPO, root } from "../test/fixtures";
import { SessionContext } from "./SessionContext";

describe("SessionContext chat tag", () => {
  // Without globals nothing unmounts between tests, and they run in any order.
  afterEach(cleanup);

  it("shows the session's tag as the server kept it before any rename (F-settings-off-7)", async () => {
    const session = (id: string) => ({ id, workspace_id: "proj", profile: "supervisor", status: "idle", mode: "interactive", created_at: 0, goal: "Ship ls --json" });
    const daemon = new FakeDaemon({
      repos: [{ repo_root: REPO, name: "proj" }],
      workspaces: [root],
      sessions: [session("sup1"), session("sup2")],
      chat: {
        state: { on: true, link: "live", org: "o_acme", me: { sub: "u_me", handle: "me" }, conversations: [] },
        messages: {}, threads: {}, pending: [], members: {}, people: [],
        sessions: { sup1: { root_id: "sup1", tag: "cache2" }, sup2: { root_id: "sup2", tag: "review" } },
      },
    });
    const client = daemon.client();
    const { store } = connectDaemon(daemon, client);
    store.dispatch({ type: "chat_state", state: { on: true, link: "live", org: "o_acme", me: { sub: "u_me", handle: "me" }, conversations: [] } });
    const shown = (root: string) => (
      <SessionContext session={{ root, repo: REPO }} route={{ screen: "session", root, repo: REPO }} navigate={() => {}} refresh={async () => {}} />
    );
    const { rerender } = render(inTestContext(shown("sup1"), { client, store }, { daemon: true, sessions: true }));
    await waitFor(() => expect(screen.getByRole("button", { name: "Rename chat tag" }).textContent).toContain("cache2"));
    rerender(inTestContext(shown("sup2"), { client, store }, { daemon: true, sessions: true }));
    await waitFor(() => expect(screen.getByRole("button", { name: "Rename chat tag" }).textContent).toContain("review"));
  });

  it("UC-30 reads the tag again when the daemon says the session changed (F-settings-off-10)", async () => {
    // A session not yet offered to the team has no tag; the server gives it one later.
    const chat = {
      state: { on: true, link: "live" as const, org: "o_acme", me: { sub: "u_me", handle: "me" }, conversations: [] },
      messages: {}, threads: {}, pending: [], members: {}, people: [],
      sessions: { sup1: { root_id: "sup1" } as { root_id: string; tag?: string } },
    };
    const daemon = new FakeDaemon({
      repos: [{ repo_root: REPO, name: "proj" }],
      workspaces: [root],
      sessions: [{ id: "sup1", workspace_id: "proj", profile: "supervisor", status: "idle", mode: "interactive", created_at: 0, goal: "Ship ls --json" }],
      chat,
    });
    const client = daemon.client();
    const { store } = connectDaemon(daemon, client);
    store.dispatch({ type: "chat_state", state: chat.state });
    const { container } = render(inTestContext(
      <SessionContext session={{ root: "sup1", repo: REPO }} route={{ screen: "session", root: "sup1", repo: REPO }} navigate={() => {}} refresh={async () => {}} />,
      { client, store }, { daemon: true, sessions: true }));
    const shown = () => within(container).getByRole("button", { name: "Rename chat tag" }).textContent;
    await waitFor(() => expect(shown()).toContain("set"));
    await act(async () => {});
    chat.sessions.sup1.tag = "cache";
    act(() => void daemon.publish("chat.changed", { payload: { org: "o_acme", what: "session", session: "sup1" } }));
    await waitFor(() => expect(shown()).toContain("cache"));
  });
});

describe("SessionContext owner_privacy", () => {
  afterEach(cleanup);

  // A session already offered to the team (it has a channel), so it is not private; `held` overrides what
  // the daemon holds of it.
  function offered(refusal?: { code: string; status: number; message: string; applied: boolean }, held: Partial<ChatSessionDTO> = {}) {
    const chat = {
      state: { on: true, link: "live" as const, org: "o_acme", me: { sub: "u_me", handle: "me" }, conversations: [] },
      messages: {}, threads: {}, pending: [], members: {}, people: [],
      sessions: { sup1: { root_id: "sup1", tag: "cache", conv: "c_sessions", private: false, ...held } as ChatSessionDTO },
      privateRefusal: refusal,
    };
    const daemon = new FakeDaemon({
      repos: [{ repo_root: REPO, name: "proj" }],
      workspaces: [root],
      sessions: [{ id: "sup1", workspace_id: "proj", profile: "supervisor", status: "idle", mode: "interactive", created_at: 0, goal: "Ship ls --json" }],
      chat,
    });
    const client = daemon.client();
    const { store } = connectDaemon(daemon, client);
    store.dispatch({ type: "chat_state", state: chat.state });
    render(inTestContext(
      <SessionContext session={{ root: "sup1", repo: REPO }} route={{ screen: "session", root: "sup1", repo: REPO }} navigate={() => {}} refresh={async () => {}} />,
      { client, store }, { daemon: true, sessions: true }));
    return { chat, daemon };
  }
  const control = () => screen.getByRole("switch");
  const offer = () => screen.getByTestId("chat-private").getAttribute("data-offered");
  const repeat = () => within(screen.getByRole("alert")).getByRole("button");
  // The daemon says the session changed, as it does when the uploader offers it again or a delete is delivered.
  const told = (daemon: FakeDaemon) => act(() => void daemon.publish("chat.changed", { payload: { org: "o_acme", what: "session", session: "sup1" } }));

  it("the owner switches a session private and back, and the offer follows the uploader's own pass", async () => {
    const { chat, daemon } = offered();
    await waitFor(() => expect(control().getAttribute("aria-checked")).toBe("false"));
    expect(offer()).toBe("true");
    fireEvent.click(control());
    await waitFor(() => expect(control().getAttribute("aria-checked")).toBe("true"));
    expect(chat.sessions.sup1.private).toBe(true);
    expect(offer()).toBe("false");
    fireEvent.click(control());
    await waitFor(() => expect(control().getAttribute("aria-checked")).toBe("false"));
    expect(chat.sessions.sup1.private).toBe(false);
    expect(offer()).toBe("false");                       // not private, but not offered until the uploader's next check
    expect(screen.queryByRole("alert")).toBeNull();
    chat.sessions.sup1.conv = "c_sessions";               // offered again, the tag unchanged: only the event says so
    told(daemon);
    await waitFor(() => expect(offer()).toBe("true"));
    expect(chat.sessions.sup1.tag).toBe("cache");
  });

  it("the stored switch shows apart from the current offer: a session not offered yet is not private", async () => {
    offered(undefined, { conv: undefined });
    await waitFor(() => expect(offer()).toBe("false"));
    expect(control().getAttribute("aria-checked")).toBe("false");
  });

  it("offline: private holds at once and the uploaded log's delete is shown as waiting, not failed", async () => {
    const { chat, daemon } = offered({ code: "chat_offline", status: 503, message: "the uploaded log is not deleted yet", applied: true });
    await waitFor(() => expect(control().getAttribute("aria-checked")).toBe("false"));
    fireEvent.click(control());
    await waitFor(() => expect(screen.getByTestId("chat-private").getAttribute("data-state")).toBe("delete-waiting"));
    expect(chat.sessions.sup1.private).toBe(true);
    expect(control().getAttribute("aria-checked")).toBe("true");
    expect(screen.queryByRole("alert")).toBeNull();
    expect(within(screen.getByTestId("chat-private")).queryAllByRole("button")).toHaveLength(0);     // nothing to repeat: it is queued
    // Later the link's delivery is refused for good: the control reads the session again and offers the repeat.
    chat.sessions.sup1.log_delete = "unconfirmed";
    told(daemon);
    await waitFor(() => expect(screen.getByTestId("chat-private").getAttribute("data-state")).toBe("delete-unconfirmed"));
    expect(screen.queryByRole("status")).toBeNull();
    expect(repeat()).toBeTruthy();
  });

  it("a delete not known to be queued is unconfirmed, and Delete again repeats it", async () => {
    const { chat } = offered({ code: "chat_connecting", status: 503, message: "Team chat is still connecting", applied: true });
    await waitFor(() => expect(control().getAttribute("aria-checked")).toBe("false"));
    fireEvent.click(control());
    await waitFor(() => expect(screen.getByTestId("chat-private").getAttribute("data-state")).toBe("delete-unconfirmed"));
    expect(control().getAttribute("aria-checked")).toBe("true");
    expect(screen.queryByRole("status")).toBeNull();
    fireEvent.click(repeat());
    await waitFor(() => expect(screen.getByTestId("chat-private").getAttribute("data-state")).toBe("idle"));
    expect(screen.queryByRole("alert")).toBeNull();
    expect(chat.sessions.sup1.private).toBe(true);
  });

  it("a delete the daemon already owes shows on load, after a restart or another window", async () => {
    offered(undefined, { private: true, conv: undefined, log_delete: "unconfirmed" });
    await waitFor(() => expect(repeat()).toBeTruthy());
    expect(control().getAttribute("aria-checked")).toBe("true");
  });

  it("a switch the daemon didn't keep stays off and says why", async () => {
    offered({ code: "transcript_unreadable", status: 503, message: "the session's transcript can't be read now", applied: false });
    await waitFor(() => expect(control().getAttribute("aria-checked")).toBe("false"));
    fireEvent.click(control());
    await waitFor(() => expect(screen.getByRole("alert")).toBeTruthy());
    expect(control().getAttribute("aria-checked")).toBe("false");
    expect(screen.getByTestId("chat-private").getAttribute("data-state")).toBe("error");
  });
});
