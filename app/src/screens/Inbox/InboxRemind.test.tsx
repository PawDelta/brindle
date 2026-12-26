import { act, cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, onTestFinished, vi } from "vitest";
import { DaemonError } from "../../api/client";
import type { InboxItemDTO } from "../../api/schema";
import { FakeDaemon } from "../../test/fakeDaemon";
import { connectDaemon, inTestContext } from "../../test/harness";
import { PendingRow } from "../Chat/Pending";
import { clearChatDrafts } from "../Session/Chat/Composer";
import { InboxScreen } from "./InboxScreen";

beforeEach(() => {
  localStorage.clear();
  clearChatDrafts();
});
afterEach(() => {
  cleanup();
  vi.useRealTimers();
});

const item: InboxItemDTO = {
  kind: "waiting_approval", reason: "Approval requested", detail: "Audit log export", doc: "d_audit",
  waiting_approval: { plan: "audit", version: 2, waiting_on: [{ sub: "ana", name: "Ana Ruiz" }], approved_by: [] },
};

function setup() {
  const state = { on: true, org: "org", me: { sub: "owner" }, conversations: [] };
  const daemon = new FakeDaemon({ inbox: [item], chat: { state, messages: {}, threads: {}, pending: [], members: {},
    people: [{ kind: "person", sub: "ana", name: "Ana Ruiz" }] } });
  const client = daemon.client();
  const { store, sync } = connectDaemon(daemon, client);
  onTestFinished(() => sync.stop());
  store.dispatch({ type: "chat_state", state: structuredClone(state) });
  const open = () => render(inTestContext(<InboxScreen client={client} refresh={sync.refresh} />,
    { store, client }, { daemon: true, sessions: true }));
  return { daemon, client, store, sync, state, open };
}

async function openShelf() {
  const shelf = within(await screen.findByRole("region", { name: "Sent to teammates" }));
  fireEvent.click(shelf.getByRole("button", { name: /sent to teammates/i }));
  return shelf;
}

async function write(text: string) {
  const shelf = await openShelf();
  fireEvent.click(await shelf.findByRole("button", { name: "Remind Ana" }));
  const box = shelf.getByRole("textbox", { name: "Reminder to Ana Ruiz" });
  fireEvent.change(box, { target: { value: text } });
  return { shelf, box };
}

const press = (box: HTMLElement) => act(async () => { fireEvent.keyDown(box, { key: "Enter" }); });

/* The outbox delivers: the message reaches the conversation carrying its key. */
const deliver = (daemon: FakeDaemon) => act(async () => {
  for (const row of [...daemon.data.chat!.pending]) {
    daemon.chatArrive(row.conv!, { seq: 1, client_id: row.client_id, text: row.text, at: Date.now() / 1000, mine: true });
  }
});

const rowText = (shelf: ReturnType<typeof within>) => shelf.getByRole("button", { name: /Audit log export/ }).textContent;

it("sends a direct message with the item linked and gives focus back to the row's Remind", async () => {
  const { daemon, open, store, state } = setup();
  open();
  const { shelf, box } = await write("Can you get to this today?");
  expect(shelf.getByTestId("library-linked").dataset.doc).toBe("d_audit");

  await press(box);

  expect(daemon.chatSent).toEqual([{ conv: "c_dm1", text: "Can you get to this today?", mentions: [], library: "d_audit" }]);
  expect(daemon.data.chat!.members.c_dm1.map((m) => m.sub)).toEqual(["owner", "ana"]);
  expect(shelf.queryByRole("textbox")).toBeNull();
  expect(document.activeElement).toBe(shelf.getByRole("button", { name: "Remind Ana" }));
  // Queued is not sent: nothing is counted until it arrives.
  expect(rowText(shelf)).not.toContain("reminded");
  await deliver(daemon);
  expect(rowText(shelf)).toContain("reminded just now");
  expect(screen.getByTestId("remind-status").textContent).toContain("Ana Ruiz");
  await act(async () => { store.dispatch({ type: "chat_state", state: { ...state, me: { sub: "other" } } }); });
  expect(screen.getByTestId("remind-status").textContent).toBe("");
});

it("keeps a late reminder answer out of the next account's Inbox", async () => {
  const { client, store, state, open } = setup();
  let release!: () => void;
  vi.spyOn(client, "chatPost").mockImplementationOnce((conv, { client_id }) => new Promise((done) => {
    release = () => done({ conv, client_id, state: "sent" });
  }));
  open();
  await press((await write("Ping")).box);
  await act(async () => { store.dispatch({ type: "chat_state", state: { ...state, me: { sub: "other" } } }); });
  const status = () => screen.getByTestId("remind-status").textContent;
  const changed = status();
  expect(changed).not.toContain("Ana Ruiz");
  await act(async () => release());
  expect(status()).toBe(changed);
});

it.each(["Ping", "Pong"])("gives the day back after a later refusal, and sending %s leaves one row", async (text) => {
  const { daemon, open } = setup();
  open();
  const { shelf, box } = await write("Ping");
  await press(box);
  const button = () => shelf.getByRole("button", { name: "Remind Ana" });
  expect(button().getAttribute("aria-disabled")).toBe("true");

  await act(async () => {
    Object.assign(daemon.data.chat!.pending[0], { state: "refused", code: "forbidden" });
    daemon.publish("chat.changed", { payload: { org: "org", what: "pending", conv: "c_dm1" } });
  });

  expect(button().getAttribute("aria-disabled")).toBeNull();
  fireEvent.click(button());
  const again = shelf.getByRole("textbox") as HTMLTextAreaElement;
  expect(again.value).toBe("Ping");
  const [{ client_id }] = daemon.data.chat!.pending;
  fireEvent.change(again, { target: { value: text } });
  await press(again);
  // Unchanged, the same row goes again; edited, the refused one is gone and only the new one waits.
  expect(daemon.data.chat!.pending).toMatchObject([{ text, state: "waiting" }]);
  expect(daemon.data.chat!.pending[0].client_id === client_id).toBe(text === "Ping");
  expect(daemon.chatSent).toHaveLength(text === "Ping" ? 1 : 2);
});

const refuse = (daemon: FakeDaemon) => act(async () => {
  Object.assign(daemon.data.chat!.pending[0], { state: "refused", code: "forbidden" });
  daemon.publish("chat.changed", { payload: { org: "org", what: "pending", conv: "c_dm1" } });
});

const sentPings = (daemon: FakeDaemon) => daemon.data.chat!.messages.c_dm1.filter((m) => m.text === "Ping");

it("sends a discarded refusal again, and it arrives once", async () => {
  const { daemon, client, store, open } = setup();
  const first = open();
  await press((await write("Ping")).box);
  first.unmount();
  await refuse(daemon);
  const [original] = daemon.data.chat!.pending;
  const thread = render(inTestContext(<PendingRow client={client} pending={original} me="owner" />, { store, client }));
  await act(async () => { fireEvent.click(thread.getByRole("button", { name: "Discard" })); });
  thread.unmount();

  open();
  const shelf = await openShelf();
  const button = await shelf.findByRole("button", { name: "Remind Ana" });
  await vi.waitFor(() => expect(button.getAttribute("aria-disabled")).toBeNull());
  fireEvent.click(button);
  await press(shelf.getByRole("textbox"));
  expect(daemon.data.chat!.pending).toMatchObject([{ client_id: original.client_id, conv: original.conv }]);
  await deliver(daemon);
  expect(sentPings(daemon)).toHaveLength(1);
});

// Unchanged text opens no direct message, so it is held on its look at the outbox, which already saw the refusal.
it.each([["Ping", "chatMessages"], ["Pong", "chatCreate"]] as const)("delivers one message when Team chat resends the refused one while sending %s waits on %s", async (text, step) => {
  const { daemon, client, open } = setup();
  open();
  const { shelf, box } = await write("Ping");
  await press(box);
  await refuse(daemon);
  const [{ conv, client_id }] = daemon.data.chat!.pending;
  fireEvent.click(shelf.getByRole("button", { name: "Remind Ana" }));
  const again = shelf.getByRole("textbox");
  fireEvent.change(again, { target: { value: text } });
  let release!: () => void;
  const held = new Promise<void>((done) => { release = done; });
  const real = client[step].bind(client) as (...args: unknown[]) => Promise<unknown>;
  vi.spyOn(client, step).mockImplementationOnce((async (...args: unknown[]) => {
    const reply = step === "chatMessages" ? await real(...args) : undefined;
    await held;
    return reply ?? real(...args);
  }) as never);
  await press(again);
  await act(async () => { await client.chatSendAgain(conv!, client_id); });
  await act(async () => release());
  await deliver(daemon);

  // Every conversation: the fake opens a new direct message each time.
  expect(Object.values(daemon.data.chat!.messages).flat().map((m) => m.text)).toEqual(["Ping"]);
});

it("posts nothing when an older lookup saves a refusal before the send's own finds the delivery", async () => {
  const { daemon, client, open } = setup();
  const post = client.chatPost.bind(client);
  vi.spyOn(client, "chatPost").mockImplementationOnce(async (...args) => {
    await post(...args);
    throw new DaemonError("unreachable", "No answer from the engine.", 0);
  });
  const lookup = client.chatMessages.bind(client);
  // Unanswered, so the saved reminder stays as the lost reply left it.
  const looks = vi.spyOn(client, "chatMessages").mockImplementation(() => new Promise<never>(() => {}));
  const first = open();
  await press((await write("Ping")).box);
  first.unmount();
  await refuse(daemon);

  let answerMount!: () => void;
  let answerSend!: () => void;
  const mount = new Promise<void>((done) => { answerMount = done; });
  const sending = new Promise<void>((done) => { answerSend = done; });
  // The mount's look reads the refusal now and answers late; the send's reads after the delivery.
  looks
    .mockImplementationOnce(async (...args) => { const page = await lookup(...args); await mount; return page; })
    .mockImplementationOnce(async (...args) => { await sending; return lookup(...args); });
  clearChatDrafts();
  open();
  const { box } = await write("Ping");
  await press(box);
  // Sent again from Team chat and delivered, its events not yet here.
  const [row] = daemon.data.chat!.pending.splice(0);
  daemon.data.chat!.messages.c_dm1 = [{ seq: 1, client_id: row.client_id, text: "Ping", at: Date.now() / 1000, mine: true }];
  await act(async () => answerMount());
  await act(async () => answerSend());

  expect(daemon.chatSent).toHaveLength(1);
});

it("allows no second message the day a delivered one has left the page", async () => {
  const { daemon, client, open } = setup();
  const post = vi.spyOn(client, "chatPost");
  const first = open();
  await press((await write("Ping")).box);
  first.unmount();
  await deliver(daemon);
  await act(async () => {
    for (let seq = 2; seq <= 61; seq++) daemon.chatArrive("c_dm1", { seq, text: "later", at: Date.now() / 1000 });
  });

  open();
  const shelf = await openShelf();
  const button = await shelf.findByRole("button", { name: "Remind Ana" });
  await vi.waitFor(() => expect(button.getAttribute("aria-disabled")).toBeNull());
  expect(rowText(shelf)).not.toContain("reminded");
  fireEvent.click(button);
  const box = shelf.getByRole("textbox") as HTMLTextAreaElement;
  expect(box.value).toBe("Ping");
  expect(shelf.getByTestId("library-linked").dataset.doc).toBe("d_audit");

  fireEvent.change(box, { target: { value: "Pong" } });
  await press(box);
  expect(post).toHaveBeenCalledTimes(1);

  fireEvent.change(box, { target: { value: "Ping" } });
  await press(box);
  expect(post.mock.calls[1][1].client_id).toBe(post.mock.calls[0][1].client_id);
  expect(daemon.chatSent).toHaveLength(1);
  expect(rowText(shelf)).toContain("reminded just now");
  expect(shelf.getByRole("button", { name: "Remind Ana" }).getAttribute("aria-disabled")).toBe("true");
});

it("does not offer someone Team chat can't message", async () => {
  const { daemon, client, open } = setup();
  daemon.data.chat!.people = [];
  const people = vi.spyOn(client, "chatPeople");
  open();
  const shelf = await openShelf();
  await act(async () => { await people.mock.results.at(-1)?.value; });
  expect(people).toHaveBeenCalled();
  expect(shelf.queryByRole("button", { name: /^Remind/ })).toBeNull();
});

it("allows one reminder a day, across a restart", async () => {
  const { daemon, open } = setup();
  const first = open();
  await press((await write("Ping")).box);
  first.unmount();
  await deliver(daemon);

  const again = open();
  let shelf = await openShelf();
  const sent = shelf.getByRole("button", { name: "Remind Ana" });
  expect(sent.getAttribute("aria-disabled")).toBe("true");
  fireEvent.click(sent);
  expect(shelf.queryByRole("textbox")).toBeNull();
  again.unmount();

  vi.useFakeTimers({ toFake: ["Date"] });
  vi.setSystemTime(Date.now() + 86_400_000);
  open();
  shelf = await openShelf();
  expect(shelf.getByRole("button", { name: "Remind Ana" }).getAttribute("aria-disabled")).toBeNull();
  expect(daemon.chatSent).toHaveLength(1);
});

it("keeps the note after an unconfirmed send and replays it once, under the same key", async () => {
  const { client, open } = setup();
  const post = vi.spyOn(client, "chatPost");
  let lose!: (error: Error) => void;
  post.mockImplementationOnce(() => new Promise((_, reject) => { lose = reject; }));
  open();
  const { shelf, box } = await write("Ping");

  await press(box);
  await press(box);
  expect(post).toHaveBeenCalledTimes(1);
  await act(async () => lose(new DaemonError("unreachable", "No answer from the engine.", 0)));

  expect((box as HTMLTextAreaElement).value).toBe("Ping");
  expect(shelf.getByRole("alert")).toBeTruthy();
  expect(shelf.getByRole("button", { name: /Audit log export/ }).textContent).not.toContain("reminded");

  await press(box);
  expect(post.mock.calls[1][1].client_id).toBe(post.mock.calls[0][1].client_id);
  expect(shelf.getByRole("button", { name: "Remind Ana" }).getAttribute("aria-disabled")).toBe("true");
});

it.each(["the wait ends", "the account changes", "the account becomes unknown"] as const)("sends nothing when %s while writing, and says so", async (what) => {
  const { daemon, store, sync, state, open } = setup();
  open();
  const { box } = await write("Ping");

  if (what === "the wait ends") {
    daemon.data.inbox = [];
    await act(() => sync.refresh());
    await press(box);
    expect((box as HTMLTextAreaElement).value).toBe("Ping");
  } else {
    const me = what === "the account changes" ? { sub: "other" } : undefined;
    await act(async () => { store.dispatch({ type: "chat_state", state: { ...state, me } }); });
    expect(screen.queryByRole("textbox")).toBeNull();
  }

  expect(what === "the wait ends" ? screen.getByText(/no longer waiting/)
    : screen.getByTestId("remind-status").textContent).toBeTruthy();
  expect(daemon.chatSent).toEqual([]);
});

it("posts once when the engine accepts a reminder but its reply is lost and the app restarts", async () => {
  const { daemon, client, open } = setup();
  const post = client.chatPost.bind(client);
  vi.spyOn(client, "chatPost").mockImplementationOnce(async (...args) => {
    await post(...args);
    throw new DaemonError("unreachable", "No answer from the engine.", 0);
  });
  const first = open();
  await press((await write("Ping")).box);
  first.unmount();

  // A fresh process: the in-memory send is gone, the saved reminder is not, and the outbox still has it.
  clearChatDrafts();
  open();
  const shelf = await openShelf();
  await shelf.findByText("sending…");
  fireEvent.click(shelf.getByRole("button", { name: "Remind Ana" }));
  expect(shelf.queryByRole("textbox")).toBeNull();

  expect(daemon.chatSent).toHaveLength(1);
  await deliver(daemon);
  expect(daemon.data.chat!.messages.c_dm1.filter((m) => m.text === "Ping")).toHaveLength(1);
});

it("sends again with the same key when a lost reply means the engine never got the reminder", async () => {
  const { daemon, client, open } = setup();
  const post = vi.spyOn(client, "chatPost");
  post.mockImplementationOnce(() => Promise.reject(new DaemonError("unreachable", "No answer from the engine.", 0)));
  const first = open();
  const sent = await write("Ping");
  fireEvent.click(sent.shelf.getByRole("button", { name: "Remove the Library link" }));
  await press(sent.box);
  first.unmount();

  clearChatDrafts();
  open();
  const { shelf, box } = await write("Ping");
  // The restored composer has no link, as the reminder was saved, and so the replay carries none either.
  expect(shelf.queryByTestId("library-linked")).toBeNull();
  await press(box);

  expect(post.mock.calls[1][1].library).toBeUndefined();
  expect(post.mock.calls[1][1].client_id).toBe(post.mock.calls[0][1].client_id);
  expect(daemon.chatSent).toHaveLength(1);
  expect(shelf.getByRole("button", { name: "Remind Ana" }).getAttribute("aria-disabled")).toBe("true");
});

it("does not start a second reminder while the first is still setting up its conversation", async () => {
  const { daemon, client, open } = setup();
  const create = client.chatCreate.bind(client);
  let release!: () => void;
  const held = new Promise<void>((done) => { release = done; });
  vi.spyOn(client, "chatCreate").mockImplementationOnce(async (...args) => {
    await held;
    return create(...args);
  });
  const first = open();
  await press((await write("Ping")).box);
  first.unmount();

  open();
  const { box } = await write("Ping");
  await press(box);
  expect(daemon.chatSent).toEqual([]);
  expect((box as HTMLTextAreaElement).value).toBe("Ping");

  await act(async () => release());
  expect(daemon.chatSent).toHaveLength(1);
});

it("posts nothing when the reminder cannot be saved first", async () => {
  const { daemon, open } = setup();
  open();
  const { shelf, box } = await write("Ping");
  const setItem = vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => {
    throw new DOMException("full", "QuotaExceededError");
  });
  await press(box);
  setItem.mockRestore();

  expect(daemon.chatSent).toEqual([]);
  expect((box as HTMLTextAreaElement).value).toBe("Ping");
  expect(shelf.getByRole("alert")).toBeTruthy();
});

it("keeps the reminder unsent when the engine refuses it before queuing it", async () => {
  const { daemon, client, open } = setup();
  vi.spyOn(client, "chatPost").mockRejectedValueOnce(new DaemonError("chat_connecting", "Team chat is connecting.", 503));
  open();
  const { shelf, box } = await write("Ping");
  await press(box);
  expect(daemon.chatSent).toEqual([]);

  await press(box);
  expect(daemon.chatSent).toHaveLength(1);
  expect(rowText(shelf)).not.toContain("reminded");
});

it.each([
  ["today", "holds an edited reminder back", 0],
  ["the next day", "posts an edited reminder under a new key", 86_400_000],
] as const)("while the unconfirmed reminder is from %s, an edit %s", async (_when, _what, shift) => {
  const { daemon, client, open } = setup();
  const post = vi.spyOn(client, "chatPost");
  post.mockImplementationOnce(() => Promise.reject(new DaemonError("unreachable", "No answer from the engine.", 0)));
  const first = open();
  await press((await write("Ping")).box);
  first.unmount();

  clearChatDrafts();
  vi.useFakeTimers({ toFake: ["Date"] });
  vi.setSystemTime(Date.now() + shift);
  open();
  const { box } = await write("Pong");
  await press(box);

  if (shift === 0) {
    expect(post).toHaveBeenCalledTimes(1);
    expect(daemon.chatSent).toEqual([]);
  } else {
    expect(post.mock.calls[1][1].text).toBe("Pong");
    expect(post.mock.calls[1][1].client_id).not.toBe(post.mock.calls[0][1].client_id);
    expect(daemon.chatSent).toHaveLength(1);
  }
  vi.useRealTimers();
});

it("does not offer another reminder the day an unchanged replay is delivered", async () => {
  const { daemon, client, open } = setup();
  const post = vi.spyOn(client, "chatPost");
  post.mockImplementationOnce(() => Promise.reject(new DaemonError("unreachable", "No answer from the engine.", 0)));
  const first = open();
  await press((await write("Ping")).box);
  first.unmount();

  clearChatDrafts();
  vi.useFakeTimers({ toFake: ["Date"] });
  vi.setSystemTime(Date.now() + 86_400_000);
  open();
  const { shelf, box } = await write("Ping");
  await press(box);
  expect(post.mock.calls[1][1].client_id).toBe(post.mock.calls[0][1].client_id);
  await deliver(daemon);

  await shelf.findByRole("button", { name: /Audit log export.*reminded just now/ });
  expect(shelf.getByRole("button", { name: "Remind Ana" }).getAttribute("aria-disabled")).toBe("true");
  expect(daemon.chatSent).toHaveLength(1);
  vi.useRealTimers();
});
