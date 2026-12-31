import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import type { DaemonClient } from "../../api/client";
import type { ChatPostDTO } from "../../store/chat";
import { createAppStore } from "../../store/store";
import { StoreContext } from "../../store/useStore";
import { hasFileNamesAsBody, MessageAttachments } from "./MessageAttachments";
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

it("keeps the file line and download when the preview cannot be decoded", async () => {
  const store = createAppStore();
  store.dispatch({ type: "chat_state", state: { on: true, org: "org", me: { sub: "one" }, conversations: [] } });
  const revoked: string[] = [];
  vi.stubGlobal("URL", class extends URL {
    static createObjectURL() { return "blob:invalid"; }
    static revokeObjectURL(url: string) { revoked.push(url); }
  });
  const client = { chatFileBytes: async () => new Blob(["invalid image"]) } as unknown as DaemonClient;
  const save = vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(() => {});
  const message = { files: [{ file: "broken", name: "broken.png", type: "image/png" }] } as ChatPostDTO;
  render(<StoreContext.Provider value={store}>
    <MessageAttachments message={message} client={client} navigate={() => undefined} />
  </StoreContext.Provider>);
  fireEvent.error(await screen.findByRole("img", { name: "broken.png" }));
  expect(screen.queryByRole("img", { name: "broken.png" })).toBeNull();
  expect(revoked).toEqual(["blob:invalid"]);
  await act(async () => { fireEvent.click(screen.getByRole("button", { name: "Download broken.png" })); });
  expect(save).toHaveBeenCalledOnce();
});

function docCards() {
  const store = createAppStore();
  const state = { on: true, org: "org", me: { sub: "one" }, conversations: [{ conv: "c", type: "channel" as const }] };
  store.dispatch({ type: "chat_state", state });
  const message = { seq: 1, id: "c:1", at: 1, by: { kind: "person" },
    library: [{ doc: "d1", title: "Billing plan", kind: "plan" }] } as ChatPostDTO;
  // A card is kept only while a window's row links its doc.
  store.dispatch({ type: "chat_open", conv: "c" });
  store.dispatch({ type: "chat_page", conv: "c", gen: store.getState().chat.gen, asked: 1,
    opened: store.getState().chat.open.c!.opened, page: { messages: [message], more: false, pending: [] } });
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
  const row = (seq: number) => ({ seq, id: `c:${seq}`, at: 1, by: { kind: "person" }, library: [{ doc: `d${seq}` }] });
  const page = (seqs: number[], tail?: { through: number; keep: number }) => store.dispatch({ type: "chat_page",
    conv: "c", gen, opened: store.getState().chat.open.c!.opened, asked: seqs.at(-1)!, ...tail,
    page: { messages: seqs.map(row), more: false, pending: [] } });
  const answered = (doc: string) => store.dispatch({ type: "chat_card", conv: "c", doc, gen, swept,
    membership: undefined, card: { link: { doc } } });
  const cards = () => Object.keys(store.getState().chat.cards);
  page(Array.from({ length: 60 }, (_, i) => i + 1));
  ["d1", "d60"].forEach(answered);
  store.dispatch({ type: "chat_close", conv: "c" });
  expect(cards()).toEqual(["c:d60"]);
  // The window stays open and its live tail moves past the only row linking the doc.
  store.dispatch({ type: "chat_open", conv: "c" });
  page([61], { through: 61, keep: 1 });
  expect(cards()).toEqual([]);
  answered("d60");     // a late answer
  expect(cards()).toEqual([]);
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

it("keeps a body of file names when its masking note only counts the files", () => {
  const files = [{ file: "f1", name: "a.txt" }, { file: "f2", name: "b.txt" }];
  const body = (which: string) => hasFileNamesAsBody({ files,
    text: `a.txt\nb.txt\n\n(${which}: secrets were masked before upload)` } as ChatPostDTO);
  expect([body("b.txt"), body("2 of the files")]).toEqual([true, false]);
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
