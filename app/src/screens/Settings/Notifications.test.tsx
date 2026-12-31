import { act, cleanup, fireEvent, render } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { ChatConvDTO, ChatMeDTO } from "../../store/chat";
import { createAppStore } from "../../store/store";
import { FakeDaemon } from "../../test/fakeDaemon";
import { inTestStore } from "../../test/harness";
import { Notifications } from "./Notifications";

afterEach(cleanup);

describe("stale_notifications", () => {
  const original: ChatMeDTO = { sub: "u_me", notify: "all", told_notify: "always" };

  async function saveAcrossRefresh(current: ChatMeDTO) {
    const store = createAppStore();
    const refresh = (me: ChatMeDTO) => store.dispatch({ type: "chat_state", state: { on: true, org: "o_team", me } });
    refresh(original);
    const client = new FakeDaemon().client();
    let finish!: (me: ChatMeDTO) => void;
    client.chatMe = () => new Promise<ChatMeDTO>((resolve) => { finish = resolve; });
    const { container } = render(inTestStore(<Notifications client={client} />, store));
    fireEvent.click(container.querySelector('input[value="mentions"]')!);
    act(() => refresh(current));
    await act(async () => finish({ ...original, notify: "mentions" }));
    return store.getState().chat.me;
  }

  it("discards a save after a direct account switch", async () => {
    const other: ChatMeDTO = { sub: "u_other", notify: "nothing" };
    expect(await saveAcrossRefresh(other)).toEqual(other);
  });

  it("applies the saved level without reverting a concurrent preference update", async () => {
    const current: ChatMeDTO = { ...original, told_notify: "asked" };
    expect(await saveAcrossRefresh(current)).toEqual({ ...current, notify: "mentions" });
  });

  it("keeps a newer level received while the save was pending", async () => {
    const current: ChatMeDTO = { ...original, notify: "nothing" };
    expect(await saveAcrossRefresh(current)).toEqual(current);
  });

  const row = { conv: "c_team", head: 1, muted: false };
  it("notification_account protects the daemon's new profile and channel from stale settings", async () => {
    const store = createAppStore();
    const state = { on: true, org: "o_team", me: original, conversations: [row] };
    store.dispatch({ type: "chat_state", state });
    const daemon = new FakeDaemon({ chat: {
      state: { ...state, me: { sub: "u_other", notify: "all" }, conversations: [{ ...row }] },
      messages: {}, threads: {}, pending: [], members: {}, people: [],
    } });
    const { container } = render(inTestStore(<Notifications client={daemon.client()} />, store));
    for (const selector of ['input[value="mentions"]', "input[data-conv]"]) {
      await act(async () => { fireEvent.click(container.querySelector(selector)!); });
    }
    expect(daemon.data.chat!.state.me?.notify).toBe("all");
    expect(daemon.data.chat!.state.conversations?.[0].muted).toBe(false);
    expect(container.querySelector('[role="alert"]')).toBeTruthy();
  });

  function startPreference(selector = "input[data-conv]") {
    const store = createAppStore();
    const refresh = (me: ChatMeDTO) => {
      store.dispatch({ type: "chat_state", state: { on: true, org: "o_team", me, conversations: [row] } });
      // Both accounts follow the same thread, each in its own Inbox snapshot.
      store.dispatch({ type: "snapshot", workspaces: [], inbox: [{
        kind: "chat_thread_reply", reason: "", item_key: "thread",
        chat: { key: "thread", org: "o_team", conv: row.conv, root: 1 },
      }] });
    };
    refresh(original);
    const client = new FakeDaemon().client();
    let resolve!: (next: ChatConvDTO) => void;
    client.chatPrefs = () => new Promise<ChatConvDTO>((done) => { resolve = done; });
    const view = render(inTestStore(<Notifications client={client} />, store));
    fireEvent.click(view.container.querySelector(selector)!);
    return {
      ...view,
      switchAccount: () => act(() => refresh({ sub: "u_other" })),
      update: (next: ChatConvDTO | null) => act(() => store.dispatch({ type: "chat_conv", conv: row.conv, row: next })),
      finish: async () => {
        await act(async () => resolve({ ...row, muted: true }));
        return store.getState().chat.convs[row.conv];
      },
    };
  }

  it("does not restore a removed channel when mute completes", async () => {
    const save = startPreference();
    save.update(null);
    expect(await save.finish()).toBeUndefined();
  });

  it("ignores a mute after leaving settings", async () => {
    const save = startPreference();
    save.unmount();
    expect(await save.finish()).toEqual(row);
  });

  it("does not mute the same channel for another account", async () => {
    const save = startPreference();
    save.switchAccount();
    expect(await save.finish()).toEqual(row);
  });

  it("applies mute without rolling back incoming messages", async () => {
    const save = startPreference();
    save.update({ ...row, head: 2 });
    expect(await save.finish()).toEqual({ ...row, head: 2, muted: true });
  });

  it("lists every followed thread, a quiet one too, and unfollows it", async () => {
    const store = createAppStore();
    store.dispatch({ type: "chat_state", state: { on: true, org: "o_team", me: original, conversations: [row] } });
    const client = new FakeDaemon().client();
    client.chatThreads = async () => ({ threads: [{ conv: row.conv, conv_name: "team", root: 7, excerpt: "<u>See</u> [notes](https://example.com)", replies: 0, last_reply_at: null }] });
    const unfollow = vi.fn(async () => row);
    client.chatPrefs = unfollow;
    const { container } = await act(async () => render(inTestStore(<Notifications client={client} />, store)));
    expect(container.querySelector(`[data-key="${row.conv}:7"]`)?.textContent).toContain("See notes");
    await act(async () => { fireEvent.click(container.querySelector(`[data-key="${row.conv}:7"] button`)!); });
    expect(unfollow).toHaveBeenCalledWith(row.conv, { follow: { root: 7, on: false } }, expect.anything());
    expect(container.querySelector(`[data-key="${row.conv}:7"]`)).toBeNull();
  });

  it("keeps the new account's matching thread visible after unfollow completes", async () => {
    const save = startPreference("[data-key=thread] button");
    save.switchAccount();
    await save.finish();
    expect(save.container.querySelector("[data-key=thread]")).toBeTruthy();
  });
});
