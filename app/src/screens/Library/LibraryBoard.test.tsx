import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import type { ChatProposalDTO } from "../../store/chat";
import { createAppStore } from "../../store/store";
import { StoreContext } from "../../store/useStore";
import { LibraryBoard } from "./LibraryBoard";
import { docQueue } from "./libraryStages";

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
