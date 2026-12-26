import { act, cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import type { AnalysisDoc, DaemonClient } from "../../api/client";
import { DaemonError } from "../../api/errors";
import type { ChatProposalDTO } from "../../store/chat";
import { libraryChangeCount } from "../../store/libraryReader";
import { createAppStore } from "../../store/store";
import { StoreContext } from "../../store/useStore";
import { LibraryBoard } from "./LibraryBoard";
import { docQueue, type DesignRecord } from "./libraryStages";

afterEach(cleanup);

it("points to @brindle on a channel's board, on a server that has it", async () => {
  const store = createAppStore();
  store.dispatch({ type: "chat_state", state: { on: true, org: "org_a", link: "live", me: { sub: "a" },
    features: ["brindle"], conversations: [{ conv: "c", type: "channel", name: "general" }] } });
  await act(async () => {
    render(<StoreContext.Provider value={store}>
      <LibraryBoard docs={[]} queue={docQueue([])} records={new Map()} folderOf={() => undefined}
        onOpen={vi.fn()} channel={{ conv: "c", name: "general", channels: [{ conv: "c", name: "general" }], pick: vi.fn() }} />
    </StoreContext.Provider>);
  });
  expect(screen.getByTestId("board-ask-brindle")).toBeTruthy();
});

it("answers a plan offer on its board card, and withdraws your own there", async () => {
  const store = createAppStore();
  store.dispatch({ type: "chat_state", state: { on: true, org: "org_a", link: "live", me: { sub: "a" }, conversations: [] } });
  const asked = { request: "wr_in", state: "submitted", offer: "plan", from: { kind: "person", sub: "b" }, about: { plan: "doc_in" }, actions: ["accept", "reject"] };
  const sent = { request: "wr_out", state: "submitted", offer: "plan", to: { sub: "b" }, about: { plan: "doc_out" }, actions: ["delete"] };
  // A request that only names a plan, and one @brindle passed on, are not offers: no row for them.
  const mentions = { ...asked, request: "wr_other", offer: undefined, about: { plan: "doc_other" } };
  const passed = { ...asked, request: "wr_passed", via: "brindle", about: { plan: "doc_other" } };
  const held = { ...asked, request: "wr_held", about: { plan: "doc_held" } };
  // Read back with the refusal of an earlier accept, as after a queued one.
  const gone = { ...asked, request: "wr_gone", about: { plan: "doc_gone" }, refused_action: "accept", refused_code: "taken" };
  const barred = { ...gone, request: "wr_barred", about: { plan: "doc_barred" }, refused_code: "forbidden" };
  // A refusal the next read answers (the offer changed) says nothing of its own.
  const stale = { ...gone, request: "wr_stale", about: { plan: "doc_stale" }, refused_code: "conflict" };
  const lost = { ...asked, request: "wr_lost", about: { plan: "doc_lost" } };
  const chatRequests = vi.fn(async ({ role }: { role?: string }) => ({ requests: role === "assignee" ? [asked, mentions, passed, held, gone, barred, stale, lost] : [sent], more: false }));
  const chatAct = vi.fn(async () => ({ request: asked }));
  const takes = { chatRequests, chatAct } as unknown as DaemonClient;
  const docs = ["in", "out", "other", "held", "gone", "barred", "stale", "lost"].map((n) => ({ id: `doc_${n}`, title: n })) as unknown as AnalysisDoc[];
  await act(async () => {
    render(<StoreContext.Provider value={store}>
      <LibraryBoard docs={docs} queue={docQueue([])} records={new Map()} folderOf={() => undefined} onOpen={vi.fn()} takes={takes} />
    </StoreContext.Provider>);
  });
  const card = (doc: string) => within(document.querySelector<HTMLElement>(`[data-card=${doc}]`)!);
  expect(card("doc_other").queryByTestId("plan-request")).toBeNull();
  for (const [doc, code] of [["doc_gone", "taken"], ["doc_barred", "forbidden"]]) {
    expect(card(doc).getByRole("status").getAttribute("data-code")).toBe(code);
    expect(card(doc).queryByRole("button", { name: "Accept" })).toBeNull();
  }
  // Someone without edit access can still turn it down, as on the request's card.
  expect(card("doc_gone").queryByRole("button", { name: "Decline" })).toBeNull();
  expect(card("doc_barred").getByRole("button", { name: "Decline" })).toBeTruthy();
  const read = libraryChangeCount();
  // Someone else holds the plan: the offer is over for this person, and ownership is not read again.
  chatAct.mockRejectedValueOnce(Object.assign(new DaemonError("taken", "taken", 409), { holder: { id: "s", name: "Sam" } }));
  await act(async () => { fireEvent.click(card("doc_held").getByRole("button", { name: "Accept" })); });
  expect(card("doc_held").getByRole("status").getAttribute("data-code")).toBe("taken");
  expect(card("doc_held").queryByRole("button", { name: "Accept" })).toBeNull();
  expect(card("doc_stale").queryByRole("alert")).toBeNull();
  expect(card("doc_stale").getByRole("button", { name: "Accept" })).toBeTruthy();
  // A plan that isn't there for this person, whatever the server calls it, ends the offer too.
  chatAct.mockRejectedValueOnce(new DaemonError("no_such_doc", "no_such_doc (HTTP 404)", 404));
  await act(async () => { fireEvent.click(card("doc_lost").getByRole("button", { name: "Accept" })); });
  expect(card("doc_lost").getByRole("status").getAttribute("data-code")).toBe("not_found");
  expect(card("doc_lost").queryByRole("button", { name: "Accept" })).toBeNull();
  // Any other refusal says why and leaves the offer to answer.
  chatAct.mockRejectedValueOnce(new DaemonError("failed", "the Library refused it", 500));
  await act(async () => { fireEvent.click(card("doc_in").getByRole("button", { name: "Accept" })); });
  expect(card("doc_in").getByRole("alert").textContent).toBe("the Library refused it");
  expect(libraryChangeCount()).toBe(read);
  await act(async () => { fireEvent.click(card("doc_in").getByRole("button", { name: "Accept" })); });
  expect(chatAct).toHaveBeenLastCalledWith("wr_in", { action: "accept" }, expect.anything());
  expect(libraryChangeCount()).toBe(read + 1);
  await act(async () => { fireEvent.click(card("doc_out").getByRole("button", { name: "Withdraw" })); });
  expect(chatAct).toHaveBeenLastCalledWith("wr_out", { action: "delete" }, expect.anything());
});

it("names the teammate who last changed the order when the board knows them", async () => {
  const store = createAppStore();
  const signIn = (sub: string) => store.dispatch({ type: "chat_state", state: { on: true, org: "org_a",
    link: "live", me: { sub }, conversations: [{ conv: "c", type: "channel" }] } });
  signIn("a");
  const order = { columns: {}, changed_by: "person_b", changed_at: Math.floor(Date.now() / 1000) };
  const client = { chatOrder: async () => order, chatPutOrder: async () => order };
  const board = (records: Map<string, DesignRecord>) => <StoreContext.Provider value={store}>
    <LibraryBoard docs={[]} queue={docQueue([])} records={records} folderOf={() => undefined}
      onOpen={vi.fn()} order={{ conv: "c", client }} />
  </StoreContext.Provider>;
  const { rerender } = render(board(new Map([["plan", { design: { ownership: {
    author: { id: "person_b", name: "Maya Chen" }, owner: null, can: {},
  } } }]])));
  const note = await screen.findByTestId("board-order-note");
  expect(note.textContent).toContain("Maya Chen");
  rerender(board(new Map()));
  expect(note.textContent).not.toContain("person_b");
  expect(note.textContent).not.toContain("Maya Chen");
  await act(async () => { signIn("person_b"); });
  expect(screen.getByTestId("board-order-note").textContent).toContain("you");
});

it("continues past an empty proposal page to an older refused publication", async () => {
  const store = createAppStore();
  const signIn = (sub: string) => store.dispatch({ type: "chat_state",
    state: { on: true, org: "org_a", link: "live", me: { sub }, conversations: [] } });
  signIn("a");
  let finish!: (page: { proposals: ChatProposalDTO[] }) => void;
  const pending = new Promise<{ proposals: ChatProposalDTO[] }>((resolve) => { finish = resolve; });
  const client = {
    chatProposals: async (conv?: string, account?: { sub: string }, proposal?: string, cursor?: string) => {
      if (account?.sub !== "a" || conv !== "c" || proposal) return { proposals: [] };
      if (cursor === "last") return pending;
      if (cursor === "older") return { proposals: [{ conv, proposal: "old", publication: "refused" as const }], next_cursor: "last" };
      return { proposals: [], next_cursor: "older" };
    },
    chatDecide: vi.fn(),
  };
  await act(async () => {
    render(<StoreContext.Provider value={store}>
      <LibraryBoard docs={[]} queue={docQueue([])} records={new Map()} folderOf={() => undefined}
        onOpen={vi.fn()} proposals={{ conv: "c", client }} />
    </StoreContext.Provider>);
  });
  await act(async () => { fireEvent.click(screen.getByTestId("more-proposals")); });
  expect(screen.getByTestId("library-proposal").dataset.state).toBe("refused");
  fireEvent.click(screen.getByTestId("more-proposals"));
  expect((screen.getByTestId("more-proposals") as HTMLButtonElement).disabled).toBe(true);
  await act(async () => { signIn("b"); });
  await act(async () => { finish({ proposals: [{ conv: "c", proposal: "late" }] }); });
  expect(screen.queryByTestId("library-proposal")).toBeNull();
  expect(screen.queryByTestId("more-proposals")).toBeNull();
});
