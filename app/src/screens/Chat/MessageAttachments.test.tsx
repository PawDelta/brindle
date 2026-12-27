import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import type { DaemonClient } from "../../api/client";
import type { ChatPostDTO } from "../../store/chat";
import { createAppStore } from "../../store/store";
import { StoreContext } from "../../store/useStore";
import { MessageAttachments } from "./MessageAttachments";
import { ChatPeopleProvider } from "./people";

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

it("download_actor cancels the download and ignores a late blob after signout", async () => {
  const store = createAppStore();
  const state = { on: true, org: "org", me: { sub: "one", handle: "one" }, conversations: [] };
  store.dispatch({ type: "chat_state", state });
  let resolve!: (blob: Blob) => void;
  const pending = new Promise<Blob>((done) => { resolve = done; });
  let cancelled = false;
  const client = { chatFileBytes: (_file: string, _account: unknown, signal?: AbortSignal) => {
    signal?.addEventListener("abort", () => { cancelled = true; });
    return pending;
  } } as unknown as DaemonClient;
  vi.stubGlobal("URL", class extends URL {
    static createObjectURL() { return "blob:attachment"; }
    static revokeObjectURL() {}
  });
  const save = vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(() => {});
  const message = { files: [{ file: "f1", name: "notes.txt" }] } as ChatPostDTO;
  render(<StoreContext.Provider value={store}>
    <MessageAttachments message={message} client={client} navigate={() => undefined} />
  </StoreContext.Provider>);
  fireEvent.click(screen.getByRole("button"));
  act(() => {
    store.dispatch({ type: "account", account: { signed_in: false } });
    store.dispatch({ type: "chat_state", state });
  });
  await act(async () => { resolve(new Blob(["private"])); });
  expect(save).not.toHaveBeenCalled();
  expect(cancelled).toBe(true);
});

function docCards() {
  const store = createAppStore();
  const state = { on: true, org: "org", me: { sub: "one" }, conversations: [{ conv: "c", type: "channel" as const }] };
  store.dispatch({ type: "chat_state", state });
  const message = { library: [{ doc: "d1", title: "Billing plan", kind: "plan" }] } as ChatPostDTO;
  let answer!: (got: unknown) => void;
  const chatLibraryLinks = vi.fn(() => new Promise((resolve) => { answer = resolve; }));
  const client = { chatLibraryLinks, chatPeople: async () => ({ people: [] }),
    chatMembers: async () => ({ members: [] }) } as unknown as DaemonClient;
  const open = () => render(<StoreContext.Provider value={store}>
    <ChatPeopleProvider client={client} conv="c">
      <MessageAttachments message={message} client={client} navigate={() => undefined} />
    </ChatPeopleProvider>
  </StoreContext.Provider>);
  return { store, state, open, answer: (link: object) => act(async () => answer({ links: [{ doc: "d1", ...link }] })),
    unlinked: () => act(async () => answer({ links: [] })) };
}

const card = () => screen.getByTestId("chat-library-card");
const open = { access: true, stage: "approved", summary: "Reconcile invoices." };

it("doc cards come back with the messages", async () => {
  const chat = docCards();
  const first = chat.open();
  await chat.answer(open);
  first.unmount();
  chat.open();
  expect(card().dataset.access).toBe("open");
  expect(card().textContent).toContain("Reconcile invoices.");
});

it("a kept doc card locks when access is gone, and another account is shown nothing kept", async () => {
  const chat = docCards();
  const first = chat.open();
  await chat.answer(open);
  first.unmount();
  const second = chat.open();
  await chat.answer({ access: false });
  expect(card().dataset.access).toBe("closed");
  expect(card().textContent).not.toContain("Reconcile invoices.");
  expect(card().querySelector("[data-stage]")?.getAttribute("data-stage")).toBeFalsy();
  second.unmount();
  chat.open().unmount();
  act(() => {
    chat.store.dispatch({ type: "chat_state", state: { ...chat.state, me: { sub: "two" } } });
  });
  chat.open();
  expect(card().dataset.access).toBe("unknown");
});

it("a kept doc card locks when nothing links the doc any more", async () => {
  const chat = docCards();
  const first = chat.open();
  await chat.answer(open);
  first.unmount();
  const second = chat.open();
  await chat.unlinked();
  expect(card().dataset.access).toBe("closed");
  second.unmount();
  chat.open();
  expect(card().dataset.access).toBe("closed");
});

it("keeps a doc card only while an open or kept row links the doc", () => {
  const { store } = docCards();
  const { gen, swept } = store.getState().chat;
  store.dispatch({ type: "chat_open", conv: "c" });
  const opened = store.getState().chat.open.c!.opened;
  const rows = Array.from({ length: 60 }, (_, i) => ({ seq: i + 1, id: `c:${i + 1}`, at: 1,
    by: { kind: "person" }, library: [{ doc: `d${i + 1}` }] }));
  store.dispatch({ type: "chat_page", conv: "c", gen, opened, asked: 60, page: { messages: rows, more: false, pending: [] } });
  for (const doc of ["d1", "d60"]) {
    store.dispatch({ type: "chat_card", conv: "c", doc, gen, swept, membership: undefined, card: { link: { doc } } });
  }
  store.dispatch({ type: "chat_close", conv: "c" });
  expect(Object.keys(store.getState().chat.cards)).toEqual(["c:d60"]);
});

it.each([
  ["one request", true],
  ["single requests to an older engine", false],
])("asks for the docs on screen in %s", async (_name, batches) => {
  const store = createAppStore();
  store.dispatch({ type: "chat_state", state: { on: true, org: "org", me: { sub: "one" }, conversations: [] } });
  const chatLibraryLinks = vi.fn(async (doc: string) => ({ links: [{ doc, access: true }] }));
  const chatLibraryLinksMany = vi.fn(async (docs: string[]) => batches
    ? { docs: Object.fromEntries(docs.map((doc) => [doc, { links: [{ doc, access: true }] }])) }
    : { links: [{ doc: docs[0], access: true }] });
  const message = { library: [{ doc: "d1" }, { doc: "d2" }] } as ChatPostDTO;
  await act(async () => { render(<StoreContext.Provider value={store}>
    <MessageAttachments message={message} client={{ chatLibraryLinks, chatLibraryLinksMany } as unknown as DaemonClient}
      navigate={() => undefined} />
  </StoreContext.Provider>); });
  expect(screen.getAllByTestId("chat-library-card").map((c) => c.dataset.access)).toEqual(["open", "open"]);
  expect([chatLibraryLinksMany.mock.calls.length, chatLibraryLinks.mock.calls.length]).toEqual([1, batches ? 0 : 1]);
});

it("marks the files the message says were masked, and no other", () => {
  const files = [
    { file: "f1", name: "env, prod.txt" },
    { file: "f2", name: "keys.txt" },
    { file: "f3", name: "notes.txt" },
  ];
  const message = {
    text: "the env\n\n(env, prod.txt, keys.txt: secrets were masked before upload)",
    files,
  } as ChatPostDTO;
  render(<MessageAttachments message={message} client={{} as DaemonClient} navigate={() => undefined} />);

  expect(screen.getAllByTestId("chat-file").map((f) => !!f.querySelector('[data-field="masked"]')))
    .toEqual([true, true, false]);
  for (const file of files) {
    expect(screen.getByRole("button", { name: (name) => name.includes(file.name) })).toBeTruthy();
  }
});
