/* A release that stopped workers says on the card what it did with them (docs/design/plan-ownership
   spec section 5.3): whose uncommitted edits were saved on their branch, whose went to the trash, and
   which worktrees were left in place. The daemon is mocked at the client boundary with the contract's
   own fixtures (tests/fixtures/plan_ownership/local), as in LibraryBoard.take.test.tsx. Asserts state
   and roles, never wording. */

import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import type { AnalysisDoc, DaemonClient } from "../../api/client";
import { DaemonError } from "../../api/errors";
import type { PlanOwnershipDTO, PlanOwnershipReplyDTO } from "../../api/schema";
import type { DocsClient } from "../Knowledge/DocsView";
import { DocsView } from "../Knowledge/DocsView";
import { docQueue } from "./libraryStages";
import takeReply from "../../../../tests/fixtures/plan_ownership/local/take.reply.json";
import releaseReply from "../../../../tests/fixtures/plan_ownership/local/release.reply.json";
import releaseTaskRunning from "../../../../tests/fixtures/plan_ownership/local/release.task_running.json";

type Reply = { status: number; body: PlanOwnershipReplyDTO };
type Refusal = { status: number; body: { error: { code: string; message: string; workers?: string[] } } };
const reply = (f: unknown) => (f as Reply).body;
const refusal = (f: unknown) => {
  const { status, body } = f as Refusal;
  const e = new DaemonError(body.error.code, body.error.message, status);
  if (body.error.workers) e.workers = body.error.workers;
  return e;
};

const DOC = "doc_plan1";
const ME = { subject: "u_priya", org_id: "org_1" };
/* Priya's plan (take.reply's block): she may release it. */
const MINE: PlanOwnershipDTO = reply(takeReply).ownership;
/* The plan's tasks: w1 and w2 have titles, w3 (a worker no task names) has none. */
const TASKS = [{ id: "w1", title: "Cache the reader", state: "merged" }, { id: "w2", title: "Sync the queue", state: "in review" }];
const docs: AnalysisDoc[] = [{ id: DOC, title: "Offline mode for the reader", updated_at: 900, can_edit: true }];

beforeEach(() => localStorage.setItem("brindle.library.view", "board"));
afterEach(() => {
  cleanup();
  localStorage.clear();
});

/* The daemon behind the board: the Library's design, whose ownership block a call's reply replaces. */
function daemon(start: PlanOwnershipDTO) {
  const state = { ownership: start, account: { ...ME } };
  const answer = (got: PlanOwnershipReplyDTO) => { state.ownership = got.ownership; return got; };
  const client = {
    docs: vi.fn(async () => ({ docs: docs.map((d) => ({ ...d })) })),
    doc: vi.fn(async (id: string) => ({ ...docs.find((d) => d.id === id), files: [], mentions: [], shared_with: [],
      design: { rev: 3, ready: true, sign_offs: [{ sub: "u_maya", rev: 3 }], ownership: state.ownership },
      tasks: TASKS })),
    docScopes: async () => ({ scopes: [] }),
    docResults: async () => ({ days: 30, minimum: 5, enough: false, briefed: 0, large: 0, compared: 0, similar: 0, with_brief: null, without_brief: null }),
    meta: vi.fn(async () => ({ api_version: "1.1" })),
    account: async () => ({ signed_in: true, ...state.account }),
    takePlan: vi.fn(),
    buildFromBoard: vi.fn(),
    assignPlan: vi.fn(),
    releasePlan: vi.fn(async () => answer(reply(releaseReply))),
    adminReleasePlan: vi.fn(),
    designPeople: vi.fn(async () => ({ people: [] })),
  };
  return { state, client, answer, docsClient: client as unknown as DocsClient & DaemonClient };
}

const card = () => screen.getByTestId("library-board").querySelector<HTMLElement>(`article:has([data-doc="${DOC}"])`)!;
const owner = () => card().querySelector("[data-field=owner]")!;
const press = (action: string) => fireEvent.click(card().querySelector(`[data-action="${action}"]`)!);
async function board(d: ReturnType<typeof daemon>) {
  render(<DocsView client={d.docsClient} queue={docQueue([])} />);
  await waitFor(() => expect(card()?.querySelector("[data-field=owner]")).not.toBeNull());
}
/* What the card says the release did with the workers it stopped, or null. */
function stopped() {
  const status = within(card()).queryByRole("status");
  if (!status) return null;
  /* What each listed worker is shown as: its task's title, or its id where none is known. */
  const shown = (field: string) => Object.fromEntries([...status.querySelectorAll(`[data-field=${field}] [data-worker]`)].map((w) => [w.getAttribute("data-worker"), w.textContent]));
  return {
    state: status.getAttribute("data-state"),
    saved: status.querySelector("[data-field=work-saved]")?.getAttribute("data-workers") ?? null,
    trashed: status.querySelector("[data-field=work-trashed]")?.getAttribute("data-workers") ?? null,
    savedAs: shown("work-saved"),
    trashedAs: shown("work-trashed"),
    restoreHint: status.querySelector("[data-field=trash-restore]")?.getAttribute("data-workers") ?? null,
    /* The trash entry each worker's restore command names, by worker. */
    restores: Object.fromEntries([...status.querySelectorAll("[data-field=trash-restore-command]")].map((r) => [r.getAttribute("data-worker"), r.querySelector("[data-entry]")?.getAttribute("data-entry")])),
    left: [...status.querySelectorAll("[data-field=worktrees-left] [data-path]")].map((p) => p.getAttribute("data-path")),
  };
}

const WORK = { work_saved: ["w1", "w3"], work_trashed: ["w2"], work_trashed_entries: [{ worker: "w2", entry: "e_w2" }], worktrees_left: ["/repo/.brindle/worktrees/feat/plan-w2"] };
const NONE = { work_saved: [], work_trashed: [], worktrees_left: [] };

it.each([
  ["some workers' edits were saved, some trashed and a worktree left", WORK,
    { state: "workers-stopped", saved: "w1 w3", trashed: "w2", savedAs: { w1: "Cache the reader", w3: "w3" }, trashedAs: { w2: "Sync the queue" }, restoreHint: null, restores: { w2: "e_w2" }, left: WORK.worktrees_left }],
  ["two workers' edits were trashed, the daemon naming one's trash entry only", { ...NONE, work_trashed: ["w2", "w3"], work_trashed_entries: [{ worker: "w3", entry: "e_w3" }] },
    { state: "workers-stopped", saved: null, trashed: "w2 w3", savedAs: {}, trashedAs: { w2: "Sync the queue", w3: "w3" }, restoreHint: "w2", restores: { w3: "e_w3" }, left: [] }],
  ["edits were only saved, one by a worker no task names", { ...NONE, work_saved: ["w1", "w3"] },
    { state: "workers-stopped", saved: "w1 w3", trashed: null, savedAs: { w1: "Cache the reader", w3: "w3" }, trashedAs: {}, restoreHint: null, restores: {}, left: [] }],
  ["nothing was saved, trashed or left", NONE, null],
])("release shows the work saved when %s", async (_why, work, shown) => {
  const d = daemon(MINE);
  d.client.releasePlan.mockImplementationOnce(async () => { throw refusal(releaseTaskRunning); });
  d.client.releasePlan.mockImplementationOnce(async () => d.answer({ ...reply(releaseReply), ...work }));
  await board(d);
  press("release");
  expect((await within(card()).findByRole("status")).getAttribute("data-code")).toBe("task_running");
  const reads = d.client.doc.mock.calls.length;
  press("release-stop-workers");
  await waitFor(() => expect(owner().getAttribute("data-state")).toBe("unassigned"));
  // Said through the card's own re-read after the release.
  await waitFor(() => expect(d.client.doc.mock.calls.length).toBeGreaterThan(reads));
  await act(async () => {});
  expect(stopped()).toEqual(shown);
});

it("a release held by an earlier one brindle can't tell has ended is taken over by the person's press", async () => {
  const d = daemon(MINE);
  const held = new DaemonError("release_running", "brindle process 41 began a release of this build", 409);
  held.takeOver = "tok_1";
  d.client.releasePlan.mockImplementationOnce(async () => { throw held; });
  await board(d);
  press("release");
  expect((await within(card()).findByRole("status")).getAttribute("data-code")).toBe("release_running");
  press("release-take-over");
  await waitFor(() => expect(owner().getAttribute("data-state")).toBe("unassigned"));
  expect(d.client.releasePlan).toHaveBeenLastCalledWith(DOC, expect.objectContaining({ takeOver: "tok_1" }));
});

it("release shows the work saved only to the account that released it", async () => {
  const d = daemon(MINE);
  let resolve!: (r: PlanOwnershipReplyDTO) => void;
  d.client.releasePlan.mockImplementationOnce(() => new Promise((r) => { resolve = r; }));
  await board(d);
  press("release");
  d.state.account = { ...ME, org_id: "org_2" };
  await act(async () => { resolve(d.answer({ ...reply(releaseReply), ...WORK })); });
  await waitFor(() => expect(card().querySelector("[data-field=ownership-actions]")!.hasAttribute("data-busy")).toBe(false));
  await act(async () => {});
  expect(stopped()).toBeNull();
});
