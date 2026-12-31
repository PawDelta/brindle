import { act, cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { DaemonError } from "../../api/errors";
import { chatWindow, type ChatPostDTO } from "../../store/chat";
import { createAppStore } from "../../store/store";
import { StoreContext, useAppState } from "../../store/useStore";
import { FakeDaemon } from "../../test/fakeDaemon";
import { MessageRow } from "./MessageRow";
import { ChatPeopleProvider } from "./people";
import { ChatReactions } from "./Reactions";

afterEach(() => { cleanup(); localStorage.clear(); });

const conv = "c_general";
const maya = { kind: "person" as const, sub: "u_maya", name: "Maya" };
const me = { sub: "u_me", name: "Jon" };
const thumbs = { emoji: "👍", count: 1, me: false, subs: [maya.sub] };

async function setup({ features = ["reactions"], archived = false, deleted = false, root }: {
  features?: string[]; archived?: boolean; deleted?: boolean; root?: number;
} = {}) {
  const post: ChatPostDTO = { seq: 1, root, by: maya, text: "Morning", deleted, reactions: [structuredClone(thumbs)] };
  const daemon = new FakeDaemon({ chat: {
    state: { on: true, link: "live", org: "org", me, features, conversations: [
      { conv, type: "channel", name: "general", state: archived ? "archived" : "active" },
    ] },
    messages: { [conv]: root ? [] : [post] }, threads: root ? { [`${conv}:${root}`]: [post] } : {},
    pending: [], members: {}, people: [maya],
  } });
  const client = daemon.client();
  const store = createAppStore();
  store.dispatch({ type: "chat_state", state: await client.chatState() });
  store.dispatch({ type: "chat_open", conv, root });
  const { gen, opened } = store.getState().chat;
  const show = (post: ChatPostDTO) => store.dispatch({ type: "chat_page", conv, root, gen, opened, asked: 0,
    page: { messages: [post] } });
  const read = async () => (root ? await client.chatThread(conv, root) : await client.chatMessages(conv)).messages![0];
  show(await read());

  function Row() {
    const message = useAppState((s) => chatWindow(s.chat, conv, root)?.messages[0]);
    return message && <MessageRow message={message} me={me.sub} client={client} navigate={vi.fn()} thread={root !== undefined} />;
  }
  const { unmount } = render(<StoreContext.Provider value={store}><ChatPeopleProvider client={client} conv={conv}>
    <ChatReactions client={client} conv={conv}><Row /></ChatReactions>
  </ChatPeopleProvider></StoreContext.Provider>);
  const reopen = () => {
    store.dispatch({ type: "chat_close", conv, root });
    store.dispatch({ type: "chat_open", conv, root });
    const { gen, opened } = store.getState().chat;
    store.dispatch({ type: "chat_page", conv, root, gen, opened, asked: 0, page: { messages: [post] } });
  };
  return { client, read, show, post, reopen, unmount, stale: () => chatWindow(store.getState().chat, conv, root)!.stale };
}

const group = () => screen.getByRole("group", { name: "Reactions" });
const chip = (emoji: string) => within(group()).getByRole("button", { name: new RegExp(emoji) });
const pressed = (emoji: string) => chip(emoji).getAttribute("aria-pressed");
const quick = () => screen.getByRole("button", { name: "React with Thumbs up" });

it("adds a quick reaction and removes your part through the chip", async () => {
  const { read } = await setup();
  const before = await within(group()).findByRole("button", { name: /👍.*Maya/ });
  fireEvent.click(quick());
  expect(pressed("👍")).toBe("true");
  expect(within(group()).getByRole("button", { name: /👍.*Maya.*Jon/ })).toBe(before);
  await act(async () => {});
  expect((await read()).reactions?.[0].count).toBe(2);
  await act(async () => { fireEvent.click(before); });
  expect(pressed("👍")).toBe("false");
  expect((await read()).reactions).toEqual([thumbs]);
});

it("adds a picker reaction to a thread reply", async () => {
  const { read } = await setup({ root: 7 });
  fireEvent.click(within(group()).getByRole("button", { name: "Add reaction" }));
  const search = screen.getByRole("combobox", { name: "Search emoji" });
  fireEvent.change(search, { target: { value: "-1" } });
  const option = await screen.findByRole("option", { name: /thumbs down/i });
  await act(async () => { fireEvent.click(option); });
  expect(screen.queryByRole("dialog")).toBeNull();
  expect((await read()).reactions?.map((r) => r.emoji)).toContain("👎");
  expect(pressed("👎")).toBe("true");
});

it("rolls back an optimistic reaction on refusal", async () => {
  const { client } = await setup();
  vi.spyOn(client, "chatReact").mockRejectedValueOnce(new DaemonError("reaction_limit", "", 409));
  fireEvent.click(quick());
  expect(pressed("👍")).toBe("true");
  await screen.findByRole("alert");
  expect(pressed("👍")).toBe("false");
});

it("keeps the last click while a write is pending and preserves an intervening page's reactions", async () => {
  const { client, post, show, read } = await setup();
  const react = client.chatReact.bind(client);
  let finish!: () => void;
  vi.spyOn(client, "chatReact").mockImplementationOnce((...args) => new Promise((resolve, reject) => {
    finish = () => { void react(...args).then(resolve, reject); };
  }));
  fireEvent.click(quick());
  fireEvent.click(chip("👍"));
  expect(pressed("👍")).toBe("false");
  const other = { emoji: "🎉", count: 1, me: false, subs: [maya.sub] };
  await act(async () => {
    // The page adds another person's reaction while our removal response is in flight.
    vi.spyOn(client, "chatReact").mockImplementationOnce(async (...args) => {
      const result = await react(...args);
      show({ ...post, reactions: [thumbs, other] });
      return result;
    });
    finish();
  });
  expect((await read()).reactions).toEqual([thumbs]);
  expect(pressed("👍")).toBe("false");
  expect(pressed("🎉")).toBe("false");
});

it("keeps an undo made after its thread was closed and opened again during the write", async () => {
  const { client, read, reopen } = await setup({ root: 7 });
  const react = client.chatReact.bind(client);
  let finish!: () => void;
  vi.spyOn(client, "chatReact").mockImplementationOnce((...args) => new Promise((resolve, reject) => {
    finish = () => { void react(...args).then(resolve, reject); };
  }));
  fireEvent.click(quick());
  act(reopen);
  fireEvent.click(chip("👍"));
  expect(pressed("👍")).toBe("false");
  await act(async () => { finish(); });
  expect((await read()).reactions).toEqual([thumbs]);
});

it.each(["leaving the channel", "a lost reply"])("sends an undo clicked during the write despite %s", async (event) => {
  const { client, read, unmount } = await setup();
  const react = client.chatReact.bind(client);
  let finish!: () => void;
  vi.spyOn(client, "chatReact").mockImplementationOnce((...args) => new Promise((resolve, reject) => {
    // The server has the reaction either way.
    finish = () => { void react(...args).then(event === "a lost reply" ? () => reject(new Error("lost")) : resolve); };
  }));
  fireEvent.click(quick());
  fireEvent.click(chip("👍"));
  if (event === "leaving the channel") unmount();
  await act(async () => { finish(); });
  await act(async () => {});
  expect((await read()).reactions).toEqual([thumbs]);
});

it("sends the last of three clicks when the write of the first never arrived", async () => {
  const { client, read } = await setup();
  let fail!: () => void;
  vi.spyOn(client, "chatReact").mockImplementationOnce(() => new Promise((_, reject) => { fail = () => reject(new Error("offline")); }));
  fireEvent.click(quick());
  fireEvent.click(chip("👍"));
  fireEvent.click(chip("👍"));
  await act(async () => { fail(); });
  await act(async () => {});
  expect((await read()).reactions?.[0]).toMatchObject({ count: 2, me: true });
});

it("shows an archived channel's reactions without letting them change", async () => {
  await setup({ archived: true });
  expect((chip("👍") as HTMLButtonElement).disabled).toBe(true);
  expect(screen.queryByRole("button", { name: "React with Thumbs up" })).toBeNull();
  expect(screen.queryByRole("button", { name: "Add reaction" })).toBeNull();
});

it("reads the message again when a page arrived during the write: it may hold a later removal by another device", async () => {
  const { client, post, show, stale } = await setup();
  const react = client.chatReact.bind(client);
  vi.spyOn(client, "chatReact").mockImplementationOnce(async (...args) => {
    const result = await react(...args);
    show({ ...post, reactions: [thumbs] });
    return result;
  });
  expect(stale()).toBe(false);
  await act(async () => { fireEvent.click(quick()); });
  expect(stale()).toBe(true);
});

it.each([{ features: [] }, { deleted: true }])("hides reaction controls with %o", async (flags) => {
  await setup(flags);
  expect(screen.queryByRole("button", { name: "React with Thumbs up" })).toBeNull();
  expect(screen.queryByRole("button", { name: "Add reaction" })).toBeNull();
  expect(screen.queryByRole("group", { name: "Reactions" })).toBeNull();
});
