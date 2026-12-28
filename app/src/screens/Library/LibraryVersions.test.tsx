import { act, cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { listedDoc, type AnalysisDoc } from "../../api/client";
import type { ChatOrderDTO, ChatProposalDTO } from "../../store/chat";
import { createAppStore } from "../../store/store";
import { StoreContext } from "../../store/useStore";
import { DocsView, type DocsClient } from "../Knowledge/DocsView";
import { LibraryBoard } from "./LibraryBoard";
import { LibraryList } from "./LibraryList";
import { ProposalCard } from "./ProposalCard";
import { docQueue, groupDocs, type DesignRecord } from "./libraryStages";

afterEach(cleanup);

/* A document of plan `v_<of>` (its own, unless it is a copy an earlier approval left of another's). */
const plan = (id: string, latest_version?: number, of = id): AnalysisDoc => ({ id, title: id, updated_at: 10, latest_version, source: { kind: "goal", ref: `v_${of}` } });
const record = (...states: ("asking" | "approved" | "archived")[]): DesignRecord =>
  ({ design: { latest_version: states.length, versions: states.map((state, i) => ({ version: i + 1, rev: i + 1, state })) } });

function renderList(docs: AnalysisDoc[], records: Map<string, DesignRecord>, onOpen = vi.fn()) {
  const groups = groupDocs(docs, "none", docQueue([]), records, []);
  render(<LibraryList client={{}} groups={groups} queue={docQueue([])} records={records} scopes={[]} folders={[]} onOpen={onOpen} />);
  return onOpen;
}
const rowOf = (id: string) => screen.getByTestId("library-list").querySelector<HTMLElement>(`li[data-doc="${id}"]`)!;

it("a plan is one row at its latest version, its earlier versions under it Archived and opened read-only", () => {
  const records = new Map([["p", record("archived", "archived", "approved")], ["fresh", { design: null } as DesignRecord]]);
  const onOpen = renderList([plan("p", 3), plan("p-copy", 1, "p"), plan("fresh")], records);
  expect(screen.getByTestId("library-list").querySelectorAll("li[data-doc]")).toHaveLength(2);
  expect(rowOf("p").querySelector("[data-field=version] [data-version]")?.getAttribute("data-version")).toBe("3");
  expect(rowOf("fresh").querySelector("[data-field=version] [data-state]")?.getAttribute("data-state")).toBe("draft");
  const archived = [...rowOf("p").querySelectorAll<HTMLElement>("[data-archived-version]")];
  expect(archived.map((li) => [li.dataset.archivedVersion, li.dataset.state])).toEqual([["2", "archived"], ["1", "archived"]]);
  expect(rowOf("fresh").querySelector("[data-archived-version]")).toBeNull();
  fireEvent.click(within(archived[0]).getByRole("button"));
  expect(onOpen).toHaveBeenCalledWith("p", false, { version: 2, readOnly: true });
  fireEvent.click(rowOf("p").querySelector<HTMLElement>("[data-field=title]")!.closest("button")!);
  expect(onOpen).toHaveBeenLastCalledWith("p");
});

it("a row whose list knows a newer version than its detail says so, and no other row does", () => {
  const records = new Map([["lag", record("archived", "approved")], ["current", record("asking")]]);
  renderList([plan("lag", 3), plan("current", 1)], records);
  expect(rowOf("lag").querySelector("[data-state=newer-pending]")?.getAttribute("role")).toBe("status");
  expect(rowOf("lag").querySelector("[data-version]")?.getAttribute("data-version")).toBe("2");
  expect(rowOf("current").querySelector("[data-state=newer-pending]")).toBeNull();
});

it.each([null, 8])("shows the local approval number and opens the local archive when the Library reports version %s", (remoteNumber) => {
  const local = { ...plan("mine"), ...listedDoc({ doc_id: "mine", latest_version: remoteNumber, local_approval_number: 6,
    local_archived_versions: [{ version: 3, rev: 5, state: "archived" }] }) };
  const detail: DesignRecord = remoteNumber === null
    ? { design: { versions: [] } }
    : { design: { latest_version: remoteNumber, versions: [{ version: 2, rev: 4, state: "archived" }, { version: remoteNumber, rev: 10, state: "asking" }] } };
  const docs = remoteNumber === null ? [local] : [local, plan("old-copy", 7, "mine")];
  const onOpen = renderList(docs, new Map([[local.id, detail]]));
  expect(rowOf("old-copy")).toBeNull();
  expect(rowOf(local.id).querySelector("[data-field=version] [data-version]")?.getAttribute("data-version")).toBe("6");
  expect(rowOf(local.id).querySelector("[data-state=newer-pending]")).toBeNull();
  const archived = [...rowOf(local.id).querySelectorAll<HTMLElement>("[data-archived-version]")];
  expect(archived.map((row) => row.dataset.archivedVersion)).toEqual(["3"]);
  fireEvent.click(within(archived[0]).getByRole("button"));
  expect(onOpen).toHaveBeenCalledWith(local.id, false, { version: 3, readOnly: true });
});

const signedIn = (sub: string) => ({ on: true, org: "org_a", link: "live" as const, me: { sub }, conversations: [] });

it("channel removal clears mounted all-channel proposals and discards queued moves", async () => {
  const store = createAppStore();
  store.dispatch({ type: "chat_state", state: signedIn("a") });
  let finishSave!: (order: ChatOrderDTO) => void;
  const saving = new Promise<ChatOrderDTO>((resolve) => { finishSave = resolve; });
  const saved: ChatOrderDTO[] = [];
  let channels = ["c", "other"];
  const client = {
    chatOrder: async () => ({ columns: { drafting: ["p", "q"] } }),
    chatPutOrder: async (_conv: string, order: ChatOrderDTO) => { saved.push(order); return saving; },
    chatProposals: async () => {
      if (!channels.length) throw new Error("offline");
      return { proposals: channels.map((conv) => ({ conv, proposal: conv })) };
    },
    chatDecide: vi.fn(),
  };
  render(<StoreContext.Provider value={store}>
    <LibraryBoard docs={[plan("p"), plan("q")]} queue={docQueue([])} records={new Map()} folderOf={() => undefined}
      onOpen={vi.fn()} order={{ conv: "c", client }} proposals={{ client }} />
  </StoreContext.Provider>);
  expect(await screen.findAllByTestId("library-proposal")).toHaveLength(2);
  const down = () => fireEvent.click(within(screen.getAllByTestId("card-order")[0]).getAllByRole("button")[1]);
  down();
  down();
  await act(async () => { store.dispatch({ type: "chat_conv", conv: "c", row: null }); });
  expect(screen.getAllByTestId("library-proposal").map((p) => p.dataset.proposal)).toEqual(["other"]);
  expect(screen.queryAllByTestId("card-order")).toHaveLength(0);
  channels = ["other"];
  await act(async () => {
    store.dispatch({ type: "chat_state", state: { ...signedIn("a"), conversations: [{ conv: "c" }, { conv: "other" }] } });
  });
  await act(async () => finishSave(saved[0]));
  expect.soft(saved).toHaveLength(1);
  await act(async () => { store.dispatch({ type: "chat_conv", conv: "other", row: null }); });
  expect(screen.queryByTestId("library-proposal")).toBeNull();
  channels = [];
  await act(async () => { store.dispatch({ type: "chat_conv", conv: "other", row: { conv: "other" } }); });
  expect(screen.queryByTestId("library-proposal")).toBeNull();
});

it("mixed columns persist only shared neighbors and keep local cards out of reordering", async () => {
  const store = createAppStore();
  store.dispatch({ type: "chat_state", state: signedIn("a") });
  let persisted: ChatOrderDTO = { columns: { drafting: ["hidden", "secret", "q"], approved: ["private", "shared"] } };
  const visible = [plan("p"), { ...plan("private"), draft: { repo: "/repo", session: "s" } },
    { ...plan("local"), local_only: true }, plan("q")];
  const docs = [...visible.map((d) => ({ ...d, title: "match " + d.title })), plan("hidden"),
    { ...plan("secret"), draft: { repo: "/repo", session: "hidden" } }];
  const client = {
    docs: async () => ({ docs }),
    doc: async () => ({}),
    docScopes: async () => ({ scopes: [] }),
    docResults: async () => ({ enough: false }),
    chatOrder: async () => persisted,
    chatPutOrder: async (_conv: string, order: ChatOrderDTO) => (persisted = order),
  };
  render(<StoreContext.Provider value={store}>
    <DocsView client={client as unknown as DocsClient} conv="c" />
  </StoreContext.Provider>);
  await screen.findAllByTestId("card-order");
  fireEvent.change(screen.getByRole("searchbox"), { target: { value: "match" } });
  const card = (id: string) => screen.getByTestId("library-board").querySelector<HTMLElement>(`[data-card="${id}"]`)!;
  expect(card("secret")).toBeNull();
  expect(card("hidden")).toBeNull();
  const arrows = within(card("p")).getByTestId("card-order");
  await act(async () => { fireEvent.click(within(arrows).getAllByRole("button")[1]); });
  expect(persisted.columns?.drafting).toEqual(["hidden", "q", "p"]);
  expect(persisted.columns?.approved).toEqual(["shared"]);
  for (const id of ["private", "local"]) {
    expect(card(id).draggable).toBe(false);
    expect(within(card(id)).queryByTestId("card-order")).toBeNull();
  }
});

it("a closed board drops queued moves when the same person signs back in", async () => {
  const store = createAppStore();
  store.dispatch({ type: "chat_state", state: signedIn("a") });
  let finish!: (order: ChatOrderDTO) => void;
  const pending = new Promise<ChatOrderDTO>((resolve) => { finish = resolve; });
  const saved: ChatOrderDTO[] = [];
  const client = {
    chatOrder: async () => ({ columns: { drafting: ["p", "q"] } }),
    chatPutOrder: async (_conv: string, order: ChatOrderDTO) => {
      saved.push(order);
      return pending;
    },
  };
  const view = render(<StoreContext.Provider value={store}>
    <LibraryBoard docs={[plan("p"), plan("q")]} queue={docQueue([])} records={new Map()} folderOf={() => undefined}
      onOpen={vi.fn()} order={{ conv: "c", client }} />
  </StoreContext.Provider>);
  const down = () => fireEvent.click(within(screen.getAllByTestId("card-order")[0]).getAllByRole("button")[1]);
  await screen.findAllByTestId("card-order");
  down();
  down();
  view.unmount();
  store.dispatch({ type: "chat_state", state: signedIn("b") });
  store.dispatch({ type: "chat_state", state: signedIn("a") });
  await act(async () => finish(saved[0]));
  expect(saved.map((o) => o.columns?.drafting)).toEqual([["q", "p"]]);
});

it("a new account reads its own channel order while the old read is pending", async () => {
  const store = createAppStore();
  store.dispatch({ type: "chat_state", state: signedIn("a") });
  let finish!: (order: ChatOrderDTO) => void;
  const pending = new Promise<ChatOrderDTO>((resolve) => { finish = resolve; });
  const client = {
    chatOrder: async () => store.getState().chat.me?.sub === "a" ? pending : { columns: { drafting: ["q", "p"] } },
    chatPutOrder: vi.fn(),
  };
  render(<StoreContext.Provider value={store}>
    <LibraryBoard docs={[plan("p"), plan("q")]} queue={docQueue([])} records={new Map()} folderOf={() => undefined}
      onOpen={vi.fn()} order={{ conv: "c", client }} />
  </StoreContext.Provider>);
  await act(async () => { store.dispatch({ type: "chat_state", state: signedIn("b") }); });
  await act(async () => finish({ columns: { drafting: ["p", "q"] } }));
  expect(screen.getByTestId("library-board").querySelector("[data-card]")?.getAttribute("data-card")).toBe("q");
});

it("UC-84 an outside agent's proposal is a Drafting card with its name, and changes nothing until a person approves it", async () => {
  const store = createAppStore();
  store.dispatch({ type: "chat_state", state: signedIn("a") });
  const proposal = { proposal: "wr_doc", conv: "c_general", what: "backlog_item", title: "Nightly fuzzing", text: "Fuzz the parser nightly.\n".repeat(40) + "<script>end</script>", proposed_by: "planner-bot" };
  const chatDecide = vi.fn(async () => ({ decided: "accepted", library: "Nightly fuzzing", publication: "queued" as const }));
  const chatProposals = vi.fn(async (): Promise<{ proposals: ChatProposalDTO[] }> => ({ proposals: [proposal] }));
  const onOpen = vi.fn();
  render(<StoreContext.Provider value={store}><LibraryBoard docs={[plan("p", 1)]} queue={docQueue([])} records={new Map()} folderOf={() => undefined} onOpen={onOpen}
    proposals={{ conv: "c_general", client: { chatProposals, chatDecide } }} /></StoreContext.Provider>);
  const card = await screen.findByTestId("library-proposal");
  expect(card.closest("[data-column]")?.getAttribute("data-column")).toBe("drafting");
  expect(card.querySelector("[data-field=proposed-by]")?.textContent).toContain("planner-bot");
  expect(card.querySelector("[data-remote=proposal-title]")).not.toBeNull();   // the agent's words, as data
  expect(card.querySelector("[data-remote=proposal-text]")?.className).not.toContain("line-clamp");
  expect(card.querySelector("[data-remote=proposal-text]")?.textContent).toBe(proposal.text);
  expect(card.querySelector("[data-field=destination]")?.textContent).toContain("org_a");
  expect(chatDecide).not.toHaveBeenCalled();
  const queued = { proposals: [{ ...proposal, publication: "queued" as const }] };
  chatProposals.mockResolvedValueOnce(queued);
  fireEvent.click(within(card).getByRole("button", { name: "Approve" }));
  await vi.waitFor(() => expect(card.dataset.state).toBe("queued"));
  chatProposals.mockResolvedValueOnce({ proposals: [{ ...proposal, publication: "refused", code: "forbidden" }] });
  await act(async () => store.dispatch({ type: "stream", message: {
    type: "event", kind: "chat.changed", id: 1, ts: 1, repo_root: null, root_id: null,
    task_id: null, agent_id: null, workspace_id: null,
    payload: { org: "org_a", what: "pending", conv: "library" },
  } }));
  await within(card).findByRole("alert");
  expect(card.dataset.state).toBe("refused");
  chatProposals.mockResolvedValueOnce(queued);
  fireEvent.click(within(card).getByRole("button"));
  await vi.waitFor(() => expect(card.dataset.state).toBe("queued"));
  chatProposals.mockResolvedValueOnce({ proposals: [] });
  await act(async () => { fireEvent.click(within(card).getByRole("button")); });
  expect(card.dataset.state).toBe("unavailable");
  chatProposals.mockResolvedValueOnce({ proposals: [{ ...proposal, publication: "published" }] });
  fireEvent.click(within(card).getByRole("button"));
  await vi.waitFor(() => expect(card.dataset.state).toBe("published"));
  expect(onOpen).not.toHaveBeenCalled();
  await act(async () => { store.dispatch({ type: "chat_state", state: signedIn("b") }); });
  expect(screen.getByTestId("library-proposal").dataset.state).toBe("open");

  chatProposals.mockRejectedValueOnce(new Error("offline"));
  const message = render(<StoreContext.Provider value={store}>
    <ProposalCard fromChat proposal={proposal} client={{ chatProposals, chatDecide }} />
  </StoreContext.Provider>);
  const chatCard = within(message.container);
  await chatCard.findByRole("alert");
  await act(async () => { fireEvent.click(chatCard.getByRole("button")); });
  expect(chatCard.getByTestId("library-proposal").dataset.state).toBe("open");
  expect(chatCard.queryByRole("alert")).toBeNull();
});

it("the board shows one card per plan, with its version", () => {
  const records = new Map([["p", record("archived", "asking")]]);
  render(<LibraryBoard docs={[plan("p", 2), plan("p-copy", 1, "p")]} queue={docQueue([])} records={records} folderOf={() => undefined} onOpen={() => undefined} />);
  const cards = screen.getByTestId("library-board").querySelectorAll<HTMLElement>("button[data-doc]");
  expect([...cards].map((c) => c.dataset.doc)).toEqual(["p"]);
  expect(cards[0].querySelector("[data-version]")?.getAttribute("data-version")).toBe("2");
});
