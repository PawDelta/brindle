import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { useState, type ReactNode } from "react";
import { afterEach, describe, expect, it } from "vitest";
import type { DaemonClient } from "../../api/client";
import type { ChatSessionDTO } from "../../store/chat";
import { FakeDaemon } from "../../test/fakeDaemon";
import { connectDaemon, inTestContext } from "../../test/harness";
import { REPO, root, worker } from "../../test/fixtures";
import { AgentMenu, SessionMenu } from "./AgentMenu";
import { useSessionPrivacy } from "./privacy";

describe("session menu owner_privacy", () => {
  // Without globals nothing unmounts between tests, and they run in any order.
  afterEach(cleanup);

  // A session already offered to the team (it has a channel), so it is not private; `held` overrides what
  // the daemon holds of it. Its ⋯ menu is open.
  function offered(refusal?: { code: string; status: number; message: string; applied: boolean }, held: Partial<ChatSessionDTO> = {}, connecting = false, inChannel = true,
    menu = (client: DaemonClient): ReactNode => <SessionMenu client={client} root="sup1" inChannel={inChannel} closeSession={{ label: "Close session", close: () => {} }} />) {
    const chat = {
      state: { on: true, link: "live" as const, org: "o_acme", me: { sub: "u_me", handle: "me" }, conversations: [] },
      messages: {}, threads: {}, pending: [], members: {}, people: [],
      sessions: { sup1: { root_id: "sup1", conv: "c_sessions", private: false, ...held } as ChatSessionDTO },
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
    if (connecting) {
      store.dispatch({ type: "chat_state", state: { on: true, link: "connecting", org: chat.state.org, conversations: [] } });
      const read = client.chatSession.bind(client);
      client.chatSession = (id) => store.getState().chat.me ? read(id) : Promise.reject(new Error("chat_connecting"));
    } else store.dispatch({ type: "chat_state", state: chat.state });
    render(inTestContext(menu(client), { client, store }, { daemon: true, sessions: true }));
    fireEvent.click(screen.getByRole("button", { name: "More actions" }));
    return { chat, client, daemon, store };
  }
  const control = () => screen.getByRole("switch");
  const offer = () => screen.getByTestId("chat-private").getAttribute("data-offered");
  const repeat = () => within(screen.getByRole("alert")).getByRole("button");
  // The daemon says the session changed, as it does when the uploader offers it again or a delete is delivered.
  const told = (daemon: FakeDaemon) => act(() => void daemon.publish("chat.changed", { payload: { org: "o_acme", what: "session", session: "sup1" } }));

  it("a daemon switch before the UI cannot opt another account into sharing", async () => {
    const { chat } = offered(undefined, { private: true });
    await waitFor(() => expect(control().getAttribute("aria-checked")).toBe("true"));
    chat.state = { ...chat.state, me: { sub: "u_other", handle: "other" } };
    fireEvent.click(control());
    await waitFor(() => expect(control().hasAttribute("disabled")).toBe(false));
    expect(chat.sessions.sup1.private).toBe(true);
    expect(screen.getByTestId("chat-private").getAttribute("data-state")).toBe("error");
  });

  it.each([
    ["is kept", "another agent", false],
    ["is refused after it was kept", "another agent", true],
    ["is refused after it was kept", "another account", true],
  ] as const)("a switch that %s while the person is on %s leaves the switch usable when they come back", async (_how, away, refused) => {
    let select!: (id: string) => void;
    function Live({ client }: { client: DaemonClient }) {
      const [id, setId] = useState("sup1");
      select = setId;
      // The session's row in the sidebar reads the same switch for its lock, whichever agent is shown.
      const row = useSessionPrivacy(client, "sup1");
      const workspace = id === "sup1" ? root : worker;
      return <>
        <output data-testid="row-private">{String(row?.private)}</output>
        <AgentMenu client={client} agent={workspace.agents![0]} workspace={workspace} root="sup1" repo={REPO} refresh={async () => {}} inChannel />
      </>;
    }
    const { chat, client, daemon, store } = offered(refused ? { code: "chat_connecting", status: 503, message: "Team chat is still connecting", applied: true } : undefined,
      {}, false, true, (client) => <Live client={client} />);
    await waitFor(() => expect(control().getAttribute("aria-checked")).toBe("false"));
    let answer!: () => void;
    const held = new Promise<void>((resolve) => { answer = resolve; });
    const put = client.chatSessionPrivate.bind(client);
    client.chatSessionPrivate = async (...args) => { await held; return put(...args); };
    fireEvent.click(control());
    expect(control().hasAttribute("disabled")).toBe(true);

    const other = { ...chat.state, me: { sub: "u_other", handle: "other" } };
    act(() => away === "another agent" ? select("w1") : store.dispatch({ type: "chat_state", state: other }));
    await act(async () => answer());
    await waitFor(() => expect(chat.sessions.sup1.private).toBe(true));
    if (!refused) told(daemon);              // the daemon announces only a switch it answered
    if (away === "another agent") await waitFor(() => expect(screen.getByTestId("row-private").textContent).toBe("true"));

    act(() => away === "another agent" ? select("sup1") : store.dispatch({ type: "chat_state", state: chat.state }));
    if (!screen.queryByRole("menu")) fireEvent.click(screen.getByRole("button", { name: "More actions" }));
    await waitFor(() => expect(control().getAttribute("aria-checked")).toBe("true"));
    expect(control().hasAttribute("disabled")).toBe(false);
  });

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
    chat.sessions.sup1.conv = "c_sessions";               // offered again: only the event says so
    told(daemon);
    await waitFor(() => expect(offer()).toBe("true"));
  });

  it("privacy_bootstrap reads the stored switch once the account is ready even without an offer", async () => {
    const { chat, store, daemon } = offered(undefined, { conv: undefined }, true);
    await act(async () => {});
    expect(screen.queryByRole("switch")).toBeNull();
    act(() => store.dispatch({ type: "chat_state", state: chat.state }));
    await waitFor(() => expect(offer()).toBe("false"));
    expect(control().getAttribute("aria-checked")).toBe("false");
    chat.sessions.sup1.private = true;
    told(daemon);
    await waitFor(() => expect(control().getAttribute("aria-checked")).toBe("true"));
    // A different member in the same organization gets a fresh read without a session event.
    chat.sessions.sup1.private = false;
    act(() => store.dispatch({ type: "chat_state", state: { ...chat.state, me: { sub: "u_other", handle: "other" } } }));
    await waitFor(() => expect(control().getAttribute("aria-checked")).toBe("false"));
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
    // Another window reopens while offline. The outstanding delete still needs attention.
    chat.sessions.sup1.private = false;
    told(daemon);
    await waitFor(() => expect(control().getAttribute("aria-checked")).toBe("false"));
    expect(screen.getByTestId("chat-private").getAttribute("data-state")).toBe("delete-waiting");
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

  it("with no channel on its repo, Private shows only while the session is private or owes a log delete", async () => {
    const { chat, daemon } = offered(undefined, { private: true, conv: undefined }, false, false);
    await waitFor(() => expect(control().getAttribute("aria-checked")).toBe("true"));
    Object.assign(chat.sessions.sup1, { private: false, log_delete: "unconfirmed" });
    told(daemon);
    await waitFor(() => expect(control().getAttribute("aria-checked")).toBe("false"));
    expect(repeat()).toBeTruthy();
    chat.sessions.sup1.log_delete = null;
    told(daemon);
    await waitFor(() => expect(screen.queryByTestId("chat-private")).toBeNull());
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
