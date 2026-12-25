import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import type { ChatProposalDTO } from "../../store/chat";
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
