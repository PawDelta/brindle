import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { DaemonError, type DaemonClient } from "../../api/client";
import type { ChatConvDTO } from "../../store/chat";
import { createAppStore } from "../../store/store";
import { StoreContext } from "../../store/useStore";
import { Members } from "./Members";

afterEach(cleanup);

describe("stale_members", () => {
  const row = { conv: "c", type: "channel", version: 1, head: 3 };
  const account = (sub: string, conversation = row) => ({ on: true, org: "org", me: { sub, handle: sub }, conversations: [conversation] });

  it("does not open the previous person's group after an account switch", async () => {
    const store = createAppStore();
    const dm = { ...row, type: "dm" };
    store.dispatch({ type: "chat_state", state: account("a", dm) });
    let resolve!: (value: ChatConvDTO) => void;
    const pending = new Promise<ChatConvDTO>((done) => { resolve = done; });
    const client = {
      chatMembers: async () => ({ members: [{ sub: "a" }, { sub: "b" }] }),
      chatPeople: async () => ({ people: [{ kind: "person", sub: "jon", name: "Jon" }] }),
      chatCreate: () => pending,
    } as unknown as DaemonClient;
    render(<StoreContext.Provider value={store}>
      <Members client={client} conv={dm} onClose={vi.fn()}
        onGroup={(made) => store.dispatch({ type: "chat_conv", conv: made.conv, row: made })} />
    </StoreContext.Provider>);
    await screen.findByRole("option", { name: "Jon" });
    fireEvent.change(screen.getByRole("combobox"), { target: { value: "person:jon" } });
    fireEvent.click(screen.getByRole("button", { name: "Add" }));
    fireEvent.click(screen.getByRole("button", { name: /Start a group/ }));
    act(() => store.dispatch({ type: "chat_state", state: account("b", dm) }));
    await act(async () => { resolve({ conv: "group", type: "dm" }); });
    expect(store.getState().chat.convs.group).toBeUndefined();
  });

  async function saving() {
    const store = createAppStore();
    store.dispatch({ type: "chat_state", state: account("a") });
    let resolve!: (value: ChatConvDTO) => void;
    let reject!: (error: DaemonError) => void;
    const pending = new Promise<ChatConvDTO>((yes, no) => { resolve = yes; reject = no; });
    const client = {
      chatMembers: async () => ({ members: [] }),
      chatPeople: async () => ({ people: [] }),
      repos: async () => [{ repo_root: "/project", name: "project" }],
      chatLinks: () => pending,
    } as unknown as DaemonClient;
    const { unmount } = render(<StoreContext.Provider value={store}>
      <Members client={client} conv={row} onClose={vi.fn()} />
    </StoreContext.Provider>);
    fireEvent.click(await screen.findByRole("checkbox"));
    fireEvent.click(screen.getByRole("button", { name: "Save links" }));
    const finish = async (conflict = false) => {
      const next = { conv: "c", version: 2, head: 3, links: [{ address: "project" }] };
      await act(async () => {
        if (conflict) reject(Object.assign(new DaemonError("conflict", "", 409), { conversation: next }));
        else resolve(next);
      });
    };
    return { store, unmount, finish, current: () => store.getState().chat.convs.c };
  }

  it("drops a link conflict after another person opens the same channel", async () => {
    const { store, finish, current } = await saving();
    act(() => store.dispatch({ type: "chat_state", state: account("b") }));
    await finish(true);
    expect(current()).toEqual(row);
    expect(screen.queryByRole("alert")).toBeNull();
  });

  it("ignores a save after the sheet closes", async () => {
    const { unmount, finish, current } = await saving();
    unmount();
    await finish();
    expect(current()).toEqual(row);
  });

  it("does not restore a removed conversation", async () => {
    const { store, finish, current } = await saving();
    act(() => store.dispatch({ type: "chat_conv", conv: "c", row: null }));
    await finish();
    expect(current()).toBeUndefined();
  });

  it("keeps messages received while saving links", async () => {
    const { store, finish, current } = await saving();
    act(() => store.dispatch({ type: "chat_conv", conv: "c", row: { ...row, head: 4, mentions: 1 } }));
    await finish();
    expect(current()).toMatchObject({ version: 2, head: 4, mentions: 1, links: [{ address: "project" }] });
  });
});
