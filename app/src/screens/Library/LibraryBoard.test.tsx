import { act, cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import type { AnalysisDoc, DaemonClient } from "../../api/client";
import type { ChatProposalDTO } from "../../store/chat";
import { libraryChangeCount } from "../../store/libraryReader";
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

it("answers a request to take a plan on its board card, and deletes your own there", async () => {
  const store = createAppStore();
  store.dispatch({ type: "chat_state", state: { on: true, org: "org_a", link: "live", me: { sub: "a" }, conversations: [] } });
  const asked = { request: "wr_in", state: "submitted", from: { kind: "person", sub: "b" }, about: { plan: "doc_in" }, actions: ["accept", "reject"] };
  const sent = { request: "wr_out", state: "submitted", to: { sub: "b" }, about: { plan: "doc_out" }, actions: ["delete"] };
  // An outside agent's request moves no plan: accepting it is the answer only.
  const agent = { ...asked, request: "wr_agent", from: { kind: "agent", sub: "ag" }, about: { plan: "doc_agent" } };
  const chatRequests = vi.fn(async ({ role }: { role?: string }) => ({ requests: role === "assignee" ? [asked, agent] : [sent], more: false }));
  const chatAct = vi.fn(async () => ({ request: asked }));
  chatAct.mockRejectedValueOnce(new Error("someone else owns this plan"));
  const takes = { chatRequests, chatAct } as unknown as DaemonClient;
  const docs = [{ id: "doc_in", title: "In" }, { id: "doc_out", title: "Out" }, { id: "doc_agent", title: "Agent" }] as unknown as AnalysisDoc[];
  await act(async () => {
    render(<StoreContext.Provider value={store}>
      <LibraryBoard docs={docs} queue={docQueue([])} records={new Map()} folderOf={() => undefined} onOpen={vi.fn()} takes={takes} />
    </StoreContext.Provider>);
  });
  const card = (doc: string) => within(document.querySelector<HTMLElement>(`[data-card=${doc}]`)!);
  const note = (doc: string) => document.querySelector(`[data-card=${doc}] [data-field=accept-plan]`)!.getAttribute("data-transfers");
  expect([note("doc_in"), note("doc_agent")]).toEqual(["true", "false"]);
  const read = libraryChangeCount();
  // Refused: the server's words are said, the request stays to be rejected, and ownership is not read again.
  await act(async () => { fireEvent.click(card("doc_in").getByRole("button", { name: "Accept" })); });
  expect(card("doc_in").getByRole("alert").textContent).toBe("someone else owns this plan");
  expect(card("doc_in").getByRole("button", { name: "Reject" })).toBeTruthy();
  expect(libraryChangeCount()).toBe(read);
  await act(async () => { fireEvent.click(card("doc_in").getByRole("button", { name: "Accept" })); });
  expect(chatAct).toHaveBeenLastCalledWith("wr_in", { action: "accept" }, expect.anything());
  expect(libraryChangeCount()).toBe(read + 1);
  await act(async () => { fireEvent.click(card("doc_out").getByRole("button", { name: "Delete the request" })); });
  expect(chatAct).toHaveBeenLastCalledWith("wr_out", { action: "delete" }, expect.anything());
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
