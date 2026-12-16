import { cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import type { AnalysisDoc } from "../../api/client";
import { LibraryBoard } from "./LibraryBoard";
import { LibraryList } from "./LibraryList";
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

it("UC-84 an outside agent's proposal is a Drafting card with its name, and changes nothing until a person approves it", async () => {
  const proposal = { proposal: "wr_doc", conv: "c_general", what: "backlog_item", title: "Nightly fuzzing", text: "Fuzz the parser nightly.", proposed_by: "planner-bot" };
  const chatDecide = vi.fn(async () => ({ decided: "accepted", library: "Nightly fuzzing" }));
  const chatProposals = vi.fn(async () => ({ proposals: [proposal] }));
  const onOpen = vi.fn();
  render(<LibraryBoard docs={[plan("p", 1)]} queue={docQueue([])} records={new Map()} folderOf={() => undefined} onOpen={onOpen}
    proposals={{ conv: "c_general", client: { chatProposals, chatDecide } }} />);
  const card = await screen.findByTestId("library-proposal");
  expect(card.closest("[data-column]")?.getAttribute("data-column")).toBe("drafting");
  expect(chatProposals).toHaveBeenCalledWith("c_general");
  expect(card.querySelector("[data-field=proposed-by]")?.textContent).toContain("planner-bot");
  expect(card.querySelector("[data-remote=proposal-title]")).not.toBeNull();   // the agent's words, as data
  expect(chatDecide).not.toHaveBeenCalled();
  fireEvent.click(within(card).getByRole("button", { name: "Approve" }));
  await vi.waitFor(() => expect(card.getAttribute("data-state")).toBe("approved"));
  expect(chatDecide).toHaveBeenCalledWith("wr_doc", { action: "add", conv: "c_general" });
  expect(onOpen).not.toHaveBeenCalled();
});

it("the board shows one card per plan, with its version", () => {
  const records = new Map([["p", record("archived", "asking")]]);
  render(<LibraryBoard docs={[plan("p", 2), plan("p-copy", 1, "p")]} queue={docQueue([])} records={records} folderOf={() => undefined} onOpen={() => undefined} />);
  const cards = screen.getByTestId("library-board").querySelectorAll<HTMLElement>("button[data-doc]");
  expect([...cards].map((c) => c.dataset.doc)).toEqual(["p"]);
  expect(cards[0].querySelector("[data-version]")?.getAttribute("data-version")).toBe("2");
});
