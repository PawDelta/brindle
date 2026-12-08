/* Plan ownership on the Library board and in the plan reader (docs/design/plan-ownership-spec.md
   section 4), with the daemon mocked at the client boundary: each call answers with the contract's
   own fixture (tests/fixtures/plan_ownership/local). Asserts state and roles, never wording. */

import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import type { AnalysisDoc, DaemonClient } from "../../api/client";
import { DaemonError } from "../../api/errors";
import type { PlanOwnershipDTO, PlanOwnershipReplyDTO } from "../../api/schema";
import { libraryChanged } from "../../store/libraryReader";
import { DocsView, type DocsClient } from "../Knowledge/DocsView";
import { ReaderOwnership } from "./PlanOwnership";
import { docQueue } from "./libraryStages";
import takeReply from "../../../../tests/fixtures/plan_ownership/local/take.reply.json";
import takeTaken from "../../../../tests/fixtures/plan_ownership/local/take.taken.json";
import buildReply from "../../../../tests/fixtures/plan_ownership/local/build.reply.json";
import buildNotCloned from "../../../../tests/fixtures/plan_ownership/local/build.not_cloned.json";
import assignReply from "../../../../tests/fixtures/plan_ownership/local/assign.reply.json";
import releaseTaskRunning from "../../../../tests/fixtures/plan_ownership/local/release.task_running.json";
import releaseReply from "../../../../tests/fixtures/plan_ownership/local/release.reply.json";
import adminReleaseReply from "../../../../tests/fixtures/plan_ownership/local/admin-release.reply.json";

type Reply = { status: number; body: PlanOwnershipReplyDTO };
type Refusal = { status: number; body: { error: { code: string; message: string; holder?: { id: string; name: string } } } };
const reply = (f: unknown) => (f as Reply).body;
const refusal = (f: unknown) => {
  const { status, body } = f as Refusal;
  const e = new DaemonError(body.error.code, body.error.message, status);
  if (body.error.holder) e.holder = body.error.holder;
  return e;
};

const DOC = "doc_plan1";
const ME = { subject: "u_priya", org_id: "org_1" };
const block = (o: Partial<PlanOwnershipDTO>): PlanOwnershipDTO => ({ ...reply(takeReply).ownership, ...o });
/* An approved plan nobody owns yet, that Priya may take, build or assign. */
const UNASSIGNED = block({ owner: null, can: { take: true, build: true, assign: true, release: false, admin_release: false } });
const docs: AnalysisDoc[] = [{ id: DOC, title: "Offline mode for the reader", updated_at: 900, can_edit: true }];

beforeEach(() => localStorage.setItem("brindle.library.view", "board"));
afterEach(() => {
  cleanup();
  localStorage.clear();
});

/* The daemon behind the board: the Library's design, whose ownership block a call's reply replaces. */
function daemon(start: PlanOwnershipDTO, api = "1.1") {
  const state = { ownership: start, account: { ...ME } };
  const answer = (got: PlanOwnershipReplyDTO) => { state.ownership = got.ownership; return got; };
  const client = {
    docs: async () => ({ docs }),
    doc: async (id: string) => ({ ...docs.find((d) => d.id === id), files: [], mentions: [], shared_with: [],
      design: { rev: 3, ready: true, sign_offs: [{ sub: "u_maya", rev: 3 }], ownership: state.ownership } }),
    docScopes: async () => ({ scopes: [] }),
    docResults: async () => ({ days: 30, minimum: 5, enough: false, briefed: 0, large: 0, compared: 0, similar: 0, with_brief: null, without_brief: null }),
    meta: async () => ({ api_version: api }),
    account: async () => ({ signed_in: true, ...state.account }),
    takePlan: vi.fn(async () => answer(reply(takeReply))),
    buildFromBoard: vi.fn(async () => answer(reply(buildReply))),
    assignPlan: vi.fn(async () => answer(reply(assignReply))),
    releasePlan: vi.fn(async () => answer(reply(releaseReply))),
    adminReleasePlan: vi.fn(async () => answer(reply(adminReleaseReply))),
    designPeople: vi.fn(async () => ({ people: [{ id: "u_jon", display_name: "Jon", email: "jon@x.com", on_plan: false, role: "member", teams: [] }] })),
  };
  return { state, client, docsClient: client as unknown as DocsClient & DaemonClient };
}

const card = () => screen.getByTestId("library-board").querySelector<HTMLElement>(`article:has([data-doc="${DOC}"])`)!;
const column = () => card()?.closest("section[data-column]")?.getAttribute("data-column");
const owner = () => card().querySelector("[data-field=owner]")!;
const actions = () => [...card().querySelectorAll("[data-field=ownership-actions] [data-action]")].map((b) => b.getAttribute("data-action"));
const press = (action: string) => fireEvent.click(card().querySelector(`[data-action="${action}"]`)!);
async function board(d: ReturnType<typeof daemon>) {
  render(<DocsView client={d.docsClient} queue={docQueue([])} />);
  await waitFor(() => expect(card()?.querySelector("[data-field=owner]")).not.toBeNull());
}

it("taking a card keeps it in Approved under the taker and Build moves it to Building", async () => {
  const d = daemon(UNASSIGNED);
  await board(d);
  expect(column()).toBe("approved");
  expect(owner().getAttribute("data-state")).toBe("unassigned");

  press("take");
  await waitFor(() => expect(owner().getAttribute("data-owner")).toBe("u_priya"));
  expect(column()).toBe("approved");
  expect(owner().getAttribute("data-mine")).toBe("true");
  expect(card().getAttribute("data-mine")).toBe("true");
  expect(d.client.takePlan).toHaveBeenCalledTimes(1);
  expect(d.client.takePlan).toHaveBeenCalledWith(DOC);

  press("build");
  await waitFor(() => expect(column()).toBe("building"));
  expect(d.client.buildFromBoard).toHaveBeenCalledWith(DOC, 3);
  expect(owner().getAttribute("data-state")).toBe("claimed");
  expect(card().querySelector("[data-field=ownership-actions]")!.getAttribute("data-state")).toBe("claimed");
});

it("offers exactly the actions the block's can allows, and none below the API with the routes", async () => {
  const d = daemon(block({}));
  await board(d);
  // take.reply: owned by Priya, who may assign, build and release.
  expect(owner().getAttribute("data-state")).toBe("owned");
  expect(actions().sort()).toEqual(["assign", "build", "release"]);
  cleanup();

  const old = daemon(block({}), "1.0");
  render(<DocsView client={old.docsClient} queue={docQueue([])} />);
  await waitFor(() => expect(column()).toBe("approved"));
  expect(card().querySelector("[data-field=owner]")).toBeNull();
  expect(card().querySelector("[data-field=ownership-actions]")).toBeNull();
});

it.each([
  ["someone else took the plan meanwhile", (d: ReturnType<typeof daemon>) => {
    d.state.ownership = block({ owner: { id: "u_sam", name: "Sam", member: true, since: 1796000050 }, can: { take: false, build: false, assign: false, release: false, admin_release: false } });
    libraryChanged();
  }, "u_sam"],
  ["the viewer switched org meanwhile", (d: ReturnType<typeof daemon>) => { d.state.account = { ...ME, org_id: "org_2" }; }, null],
])("drops a take's reply when %s", async (_why, meanwhile, shownOwner) => {
  const d = daemon(UNASSIGNED);
  let resolve!: (r: PlanOwnershipReplyDTO) => void;
  d.client.takePlan.mockImplementationOnce(() => new Promise((r) => { resolve = r; }));
  await board(d);
  press("take");
  expect(card().querySelector('[data-action="take"]')!.hasAttribute("disabled")).toBe(true);
  meanwhile(d);
  if (shownOwner) await waitFor(() => expect(owner().getAttribute("data-owner")).toBe(shownOwner));
  await act(async () => { resolve(reply(takeReply)); });
  await waitFor(() => expect(card().querySelector("[data-field=ownership-actions]")!.hasAttribute("data-busy")).toBe(false));
  expect(owner().getAttribute("data-owner")).toBe(shownOwner);
  expect(card().querySelector("[role=status]")).toBeNull();
});

it.each([
  ["take", "take", takeTaken, "taken"],
  ["build", "build", buildNotCloned, "not_cloned"],
] as const)("shows a refused %s in place on the card", async (action, method, fixture, code) => {
  const d = daemon(UNASSIGNED);
  const call = method === "take" ? d.client.takePlan : d.client.buildFromBoard;
  call.mockImplementationOnce(async () => { throw refusal(fixture); });
  await board(d);
  press(action);
  const status = await within(card()).findByRole("status");
  expect(status.getAttribute("data-code")).toBe(code);
  expect(column()).toBe("approved");
});

it("assigns through the teammate picker, and an admin releases with a reason", async () => {
  const d = daemon(block({}));
  await board(d);
  press("assign");
  const picker = await within(card()).findByRole("combobox");
  await waitFor(() => expect(within(picker).getAllByRole("option").length).toBe(2));
  fireEvent.change(picker, { target: { value: "u_jon" } });
  press("assign-confirm");
  await waitFor(() => expect(owner().getAttribute("data-owner")).toBe("u_jon"));
  expect(d.client.assignPlan).toHaveBeenCalledWith(DOC, "u_jon");

  cleanup();
  const admin = daemon(block({ owner: { id: "u_sam", name: "Sam", member: false, since: 1796000050 }, can: { admin_release: true } }));
  await board(admin);
  expect(owner().getAttribute("data-member")).toBe("false");
  press("admin_release");
  expect(card().querySelector<HTMLButtonElement>('[data-action="admin-release-confirm"]')!.disabled).toBe(true);
  fireEvent.change(within(card()).getByRole("textbox"), { target: { value: "Sam has left the team." } });
  press("admin-release-confirm");
  await waitFor(() => expect(owner().getAttribute("data-state")).toBe("unassigned"));
  expect(admin.client.adminReleasePlan).toHaveBeenCalledWith(DOC, "Sam has left the team.");
  expect(card().querySelector('[data-state="admin-reason"]')).not.toBeNull();
});

it("a release refused while a task runs offers to stop the workers and release", async () => {
  const d = daemon(block({}));
  d.client.releasePlan.mockImplementationOnce(async () => { throw refusal(releaseTaskRunning); });
  await board(d);
  press("release");
  expect((await within(card()).findByRole("status")).getAttribute("data-code")).toBe("task_running");
  press("release-stop-workers");
  await waitFor(() => expect(owner().getAttribute("data-state")).toBe("unassigned"));
  expect(d.client.releasePlan).toHaveBeenLastCalledWith(DOC, { stopWorkers: true });
});

it("the plan reader names who wrote and who owns the plan, with the same actions", async () => {
  const d = daemon(block({ owner: { id: "u_sam", name: "Sam", member: true, since: 1796000050 }, can: { take: false, build: true, release: true, assign: true, admin_release: false } }));
  d.state.account = { subject: "u_maya", org_id: "org_1" };
  render(<ReaderOwnership client={d.docsClient} docId={DOC} />);
  const strip = await screen.findByTestId("plan-ownership");
  expect(strip.querySelector('[data-state="owned-by"]')).not.toBeNull();
  // The author's own copy, now Sam's.
  expect(within(strip).getByRole("note").getAttribute("data-state")).toBe("taken");
  fireEvent.click(strip.querySelector('[data-action="build"]')!);
  await waitFor(() => expect(screen.getByTestId("plan-ownership").getAttribute("data-state")).toBe("claimed"));
  expect(d.client.buildFromBoard).toHaveBeenCalledWith(DOC, 3);
});
