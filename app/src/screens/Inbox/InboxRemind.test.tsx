import { act, cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, onTestFinished, vi } from "vitest";
import { DaemonError } from "../../api/client";
import type { InboxItemDTO } from "../../api/schema";
import { FakeDaemon } from "../../test/fakeDaemon";
import { connectDaemon, inTestContext } from "../../test/harness";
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
  const daemon = new FakeDaemon({ inbox: [item], chat: { state, messages: {}, threads: {}, pending: [], members: {}, people: [] } });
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

it("sends a direct message with the item linked and gives focus back to the row's Remind", async () => {
  const { daemon, open } = setup();
  open();
  const { shelf, box } = await write("Can you get to this today?");
  expect(shelf.getByTestId("library-linked").dataset.doc).toBe("d_audit");

  await press(box);

  expect(daemon.chatSent).toEqual([{ conv: "c_dm1", text: "Can you get to this today?", mentions: [], library: "d_audit" }]);
  expect(daemon.data.chat!.members.c_dm1.map((m) => m.sub)).toEqual(["owner", "ana"]);
  expect(shelf.queryByRole("textbox")).toBeNull();
  expect(document.activeElement).toBe(shelf.getByRole("button", { name: "Remind Ana" }));
  expect(shelf.getByRole("button", { name: /Audit log export.*reminded just now/ })).toBeTruthy();
  expect(screen.getByTestId("remind-status").textContent).toContain("Ana Ruiz");
});

it("allows one reminder a day, across a restart", async () => {
  const { daemon, open } = setup();
  const first = open();
  await press((await write("Ping")).box);
  first.unmount();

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

it.each(["the wait ends", "the account changes"] as const)("sends nothing when %s while writing, and says so", async (what) => {
  const { daemon, store, sync, state, open } = setup();
  open();
  const { box } = await write("Ping");

  if (what === "the wait ends") {
    daemon.data.inbox = [];
    await act(() => sync.refresh());
    await press(box);
    expect((box as HTMLTextAreaElement).value).toBe("Ping");
  } else {
    await act(async () => { store.dispatch({ type: "chat_state", state: { ...state, me: { sub: "other" } } }); });
    expect(screen.queryByRole("textbox")).toBeNull();
  }

  expect(what === "the wait ends" ? screen.getByText(/no longer waiting/)
    : screen.getByTestId("remind-status").textContent).toBeTruthy();
  expect(daemon.chatSent).toEqual([]);
});
