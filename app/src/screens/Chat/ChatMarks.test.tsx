import { act, cleanup, fireEvent, render, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { DaemonClient } from "../../api/client";
import type { InboxItemDTO } from "../../api/schema";
import type { AppUpdates } from "../../api/tauri";
import { AppUpdateProvider } from "../../components/AppUpdateBanner";
import { Sidebar } from "../../components/Sidebar";
import type { ChatConvDTO, ChatPostDTO, ChatStateDTO } from "../../store/chat";
import { SessionsProvider } from "../../store/sessions";
import { UsageProvider } from "../../store/usage";
import { BASE_URL, FakeDaemon, TOKEN } from "../../test/fakeDaemon";
import { REPO } from "../../test/fixtures";
import { connectDaemon, inTestContext } from "../../test/harness";
import { watchInbox } from "../Inbox/notify";
import { ChannelView } from "./ChannelView";

beforeEach(() => localStorage.clear());
afterEach(cleanup);

const channel = (conv: string, fields: Partial<ChatConvDTO> = {}): ChatConvDTO =>
  ({ conv, type: "channel", name: conv.slice(2), visibility: "open", state: "active", head: 3, read_seq: 3, mentions: 0, version: 1, links: [], ...fields });
const mention = (conv: string, seq: number): InboxItemDTO => ({
  kind: "chat_mention", reason: "Mentioned you", inbox_group: "from_team", read: false, item_key: `chat:${conv}:${seq}`, excerpt: "@me can you look?",
  chat: { key: `chat:${conv}:${seq}`, org: "o_acme", conv, conv_name: conv.slice(2), seq, sender: { kind: "person", sub: "u_jon", handle: "jon" }, sender_kind: "person" },
});
const post = (seq: number, fields: Partial<ChatPostDTO> = {}): ChatPostDTO =>
  ({ id: `m${seq}`, seq, at: 1765238400 + seq, by: { kind: "person", sub: "u_jon", handle: "jon" }, text: `message ${seq}`, kind: "message", ...fields });

function mount() {
  const state: ChatStateDTO = { on: true, link: "live", org: "o_acme", me: { sub: "u_me", handle: "me", notify: "all" },
    conversations: [channel("c_general"), channel("c_dev"), channel("c_random", { muted: true }), channel("d_jon", { type: "dm" })] };
  const daemon = new FakeDaemon({ repos: [{ repo_root: REPO, name: "proj" }], inbox: [], chat: {
    state, threads: {}, pending: [], members: {}, people: [],
    messages: { c_general: [post(1), post(2), post(3), post(4, { text: "@me @ana can you look?",
      notices: [{ type: "not_member", sub: "u_ana", handle: "ana", offer: "add", sees_history: true },
        // Kept from when a session could be mentioned: there is nobody to add.
        { type: "owner_not_member", handle: "maya", offer: "add" }] })] } } });
  const client = new DaemonClient({ baseUrl: BASE_URL, token: TOKEN, fetch: daemon.fetch });
  const { store, sync } = connectDaemon(daemon, client);
  store.dispatch({ type: "chat_state", state });
  const notify = vi.fn();
  const count = vi.fn();
  const stop = watchInbox(store, { notify, count });
  render(inTestContext(
    <AppUpdateProvider updates={{} as AppUpdates}><SessionsProvider client={client}><UsageProvider client={client}>
      <Sidebar route={{ screen: "new" }} navigate={vi.fn()} refresh={sync.refresh} />
    </UsageProvider></SessionsProvider></AppUpdateProvider>, { client, store }, { daemon: true, providers: true }));
  // What the server sends: the conversation's new head (and mention count), and any Inbox row.
  const arrive = async (conv: string, fields: Partial<ChatConvDTO>, ...inbox: InboxItemDTO[]) => {
    daemon.data.inbox = [...(daemon.data.inbox ?? []), ...inbox];
    const row = { ...store.getState().chat.convs[conv], ...fields };
    const chat = daemon.data.chat!;
    chat.state.conversations = chat.state.conversations?.map((current) => current.conv === conv ? { ...row } : current);
    store.dispatch({ type: "chat_conv", conv, row });
    await act(async () => { await sync.refresh(); });
  };
  const side = (conv: string) => document.querySelector<HTMLElement>(`button[data-conv="${conv}"]`)!;
  return { daemon, client, store, sync, notify, count, stop, arrive, side };
}

describe("chat marks", () => {
  it("marks the Chat place with a dot for an unread message, and with the number of what is for the person: direct messages and mentions", async () => {
    const { sync, stop, arrive } = mount();
    const place = () => document.querySelector<HTMLElement>('[data-place="chat"]')!;
    await waitFor(() => expect(place()).toBeTruthy());
    await arrive("c_random", { head: 4, unread: true });         // muted: no mark
    expect(within(place()).queryByTestId("chat-dot")).toBeNull();
    const quiet = place().getAttribute("aria-label");
    await arrive("c_dev", { head: 4, unread: true });
    expect(within(place()).getByTestId("chat-dot").dataset.needs).toBeUndefined();
    expect(within(place()).queryByTestId("chat-badge")).toBeNull();
    expect(place().getAttribute("aria-label")).not.toBe(quiet);  // said, not only shown
    await arrive("d_jon", { head: 4, unread: true, behind: true, unread_messages: 0 });     // not fetched yet
    expect(within(place()).getByTestId("chat-dot").dataset.needs).toBe("true");
    await arrive("d_jon", { behind: false, unread_messages: 1 });
    expect(within(place()).getByTestId("chat-badge").textContent).toBe("1");
    expect(within(place()).queryByTestId("chat-dot")).toBeNull();
    await arrive("c_general", { head: 4, unread: true, mentions: 2 });
    expect(within(place()).getByTestId("chat-badge").textContent).toBe("3");
    stop();
    sync.stop();
  });

  it("c2 a mention raises the Inbox number, marks the channel and notifies; an ordinary message, a muted channel, a non-member mention and pause each behave as specified", async () => {
    const { daemon, client, store, sync, notify, count, stop, arrive, side } = mount();
    await waitFor(() => expect(side("c_general")).toBeTruthy());
    await act(async () => { await sync.refresh(); });
    expect(side("c_general").dataset.mark).toBe("none");

    // A mention: the Inbox number goes up, the channel is marked with a count, and it notifies.
    await arrive("c_general", { head: 4, unread: true, mentions: 1 }, mention("c_general", 4));
    expect(count).toHaveBeenLastCalledWith(1);
    expect(notify).toHaveBeenCalledTimes(1);
    expect(side("c_general").dataset.mark).toBe("mention");
    expect(side("c_general").querySelector("[data-testid=conv-count]")?.textContent).toBe("1");

    // An ordinary message: the name goes bold, no number, no notification, the Inbox number stays.
    await arrive("c_dev", { head: 4, unread: true });
    expect(side("c_dev").dataset.mark).toBe("unread");
    expect(side("c_dev").querySelector("[data-testid=conv-count]")).toBeNull();
    // A direct message is for the person. From a daemon that sends no count it is only unread. While the
    // daemon is still fetching it, it is marked as for them with no number; once counted, the number shows.
    await arrive("d_jon", { head: 4, unread: true });
    expect(side("d_jon").dataset.mark).toBe("unread");
    await arrive("d_jon", { behind: true, unread_messages: 0 });
    expect(side("d_jon").dataset.mark).toBe("direct");
    expect(side("d_jon").querySelector("[data-testid=conv-count]")).toBeNull();
    await arrive("d_jon", { behind: false, unread_messages: 2 });
    expect(side("d_jon").dataset.mark).toBe("direct");
    expect(side("d_jon").querySelector("[data-testid=conv-count]")?.textContent).toBe("2");
    expect(notify).toHaveBeenCalledTimes(1);
    expect(count).toHaveBeenLastCalledWith(1);

    // A muted channel: an ordinary message leaves no mark; a mention of the person still marks and notifies.
    await arrive("c_random", { head: 4, unread: true });
    expect(side("c_random").dataset.mark).toBe("none");
    await arrive("c_random", { head: 5, unread: true, mentions: 1 }, mention("c_random", 5));
    expect(side("c_random").dataset.mark).toBe("mention");
    expect(notify).toHaveBeenCalledTimes(2);
    expect(count).toHaveBeenLastCalledWith(2);

    // Opening the channel at its end clears its mark (the read marker), and a mention of someone outside it
    // offers to add them, told of that message.
    vi.spyOn(document, "hasFocus").mockReturnValue(true);       // the app's window is in front
    render(inTestContext(<ChannelView client={client} conv="c_general" navigate={vi.fn()} />, { client, store }, { daemon: true }));
    await waitFor(() => expect(daemon.chatReads).toContainEqual({ conv: "c_general", seq: 4 }));
    await waitFor(() => expect(side("c_general").dataset.mark).toBe("none"));
    expect(count).toHaveBeenLastCalledWith(1);
    const offered = (type: string) => document.querySelector<HTMLElement>(`li[data-notice="${type}"]`)!;
    await waitFor(() => expect(offered("not_member")).toBeTruthy());
    expect(within(offered("owner_not_member")).queryByTestId("notice-add")).toBeNull();
    const chat = daemon.data.chat!;
    const original = chat.state;
    chat.state = { ...original, org: "other" };
    await act(async () => { fireEvent.click(within(offered("not_member")).getByTestId("notice-add")); });
    expect(chat.members.c_general ?? []).toHaveLength(0);
    expect(offered("not_member").dataset.state).toBe("failed");
    chat.state = original;
    const before = daemon.requests.length;
    fireEvent.click(within(offered("not_member")).getByTestId("notice-add"));
    await waitFor(() => expect(offered("not_member").dataset.state).toBe("added"));
    expect(daemon.requests.slice(before).filter((r) => r.method === "POST" && r.path === "/chat/conversations/c_general/members").map((r) => r.body))
      .toEqual([{ add: [{ kind: "person", id: "u_ana" }], notify_seq: 4 }]);

    // A pause: a mention still moves the Inbox number but notifies only when the pause ends.
    vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout", "Date"] });
    vi.setSystemTime(1_800_000_000_000);                         // on a whole second: the pause ends in exactly 60s
    try {
      store.dispatch({ type: "chat_me", me: { sub: "u_me", handle: "me", notify: "all", pause_until: 1_800_000_000 + 60 } });
      const before = count.mock.lastCall![0] as number;
      await arrive("c_dev", { head: 5, unread: true, mentions: 1 }, mention("c_dev", 5));
      expect(count).toHaveBeenLastCalledWith(before + 1);
      expect(side("c_dev").dataset.mark).toBe("mention");
      expect(notify).toHaveBeenCalledTimes(2);
      act(() => { vi.advanceTimersByTime(60_000); });
      expect(notify).toHaveBeenCalledTimes(3);
    } finally {
      vi.useRealTimers();
      stop();
      sync.stop();
    }
  });
});
