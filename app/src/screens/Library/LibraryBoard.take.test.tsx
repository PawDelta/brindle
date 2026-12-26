/* Plan ownership on the Library board and in the plan reader (docs/design/plan-ownership/spec.md
   section 4), with the daemon mocked at the client boundary: each call answers with the contract's
   own fixture (tests/fixtures/plan_ownership/local). Asserts state and roles, never wording. */

import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { UNOWNED, type AnalysisDoc, type DaemonClient } from "../../api/client";
import { DaemonError } from "../../api/errors";
import type { PlanOwnershipDTO, PlanOwnershipReplyDTO } from "../../api/schema";
import { libraryChanged, PLAN_EVENTS_SETTLE_MS } from "../../store/libraryReader";
import { createAppStore } from "../../store/store";
import { StoreContext } from "../../store/useStore";
import { DocsView, type DocsClient } from "../Knowledge/DocsView";
import { ownershipState, ReaderOwnership } from "./PlanOwnership";
import { docQueue } from "./libraryStages";
import takeReply from "../../../../tests/fixtures/plan_ownership/local/take.reply.json";
import takeTaken from "../../../../tests/fixtures/plan_ownership/local/take.taken.json";
import buildReply from "../../../../tests/fixtures/plan_ownership/local/build.reply.json";
import buildClaimed from "../../../../tests/fixtures/plan_ownership/local/build.claimed.json";
import buildNotCloned from "../../../../tests/fixtures/plan_ownership/local/build.not_cloned.json";
import assignReply from "../../../../tests/fixtures/plan_ownership/local/assign.reply.json";
import releaseTaskRunning from "../../../../tests/fixtures/plan_ownership/local/release.task_running.json";
import releaseUnpushed from "../../../../tests/fixtures/plan_ownership/local/release.unpushed.json";
import assignTaskRunning from "../../../../tests/fixtures/plan_ownership/local/assign.task_running.json";
import assignUnpushed from "../../../../tests/fixtures/plan_ownership/local/assign.unpushed.json";
import releaseReply from "../../../../tests/fixtures/plan_ownership/local/release.reply.json";
import adminReleaseReply from "../../../../tests/fixtures/plan_ownership/local/admin-release.reply.json";
import assignConflict from "../../../../tests/fixtures/plan_ownership/local/assign.conflict.json";

type Reply = { status: number; body: PlanOwnershipReplyDTO };
type Refusal = { status: number; body: { error: { code: string; message: string; holder?: { id: string; name: string }; workers?: string[]; ownership?: PlanOwnershipDTO } } };
const reply = (f: unknown) => (f as Reply).body;
const refusal = (f: unknown) => {
  const { status, body } = f as Refusal;
  const e = new DaemonError(body.error.code, body.error.message, status);
  if (body.error.holder) e.holder = body.error.holder;
  if (body.error.workers) e.workers = body.error.workers;
  if (body.error.ownership) e.ownership = body.error.ownership;
  return e;
};

const DOC = "doc_plan1";
const ME = { subject: "u_priya", org_id: "org_1" };
const block = (o: Partial<PlanOwnershipDTO>): PlanOwnershipDTO => ({ ...reply(takeReply).ownership, ...o });
/* An approved plan nobody owns yet, that Priya may take, build or assign. */
const UNASSIGNED = block({ owner: null, can: { take: true, build: true, assign: true, release: false, admin_release: false } });
/* What a release or an assign of Priya's plan (take.reply's block) names as the owner the card showed. */
const SHOWN = { expectedOwner: "u_priya" };
const docs: AnalysisDoc[] = [{ id: DOC, title: "Offline mode for the reader", updated_at: 900, can_edit: true }];

beforeEach(() => localStorage.setItem("brindle.library.view", "board"));
afterEach(() => {
  cleanup();
  localStorage.clear();
});

/* The daemon behind the board: the Library's design, whose ownership block a call's reply replaces. */
function daemon(start: PlanOwnershipDTO, api = "1.1", design: Record<string, unknown> = { ready: true, sign_offs: [{ sub: "u_maya", rev: 3 }] }) {
  const state = { ownership: start, account: { ...ME } };
  const answer = (got: PlanOwnershipReplyDTO) => { state.ownership = got.ownership; return got; };
  const client = {
    // A fresh listing each time, as the daemon sends it.
    docs: vi.fn(async () => ({ docs: docs.map((d) => ({ ...d })) })),
    doc: vi.fn(async (id: string) => ({ ...docs.find((d) => d.id === id), files: [], mentions: [], shared_with: [],
      design: { rev: 3, ...design, ownership: state.ownership } })),
    docScopes: async () => ({ scopes: [] }),
    docResults: async () => ({ days: 30, minimum: 5, enough: false, briefed: 0, large: 0, compared: 0, similar: 0, with_brief: null, without_brief: null }),
    meta: vi.fn(async () => ({ api_version: api, plan_parts: true })),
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

  // Below it a claimed build leaves the card where the plan itself puts it: columns ignore the block too.
  const old = daemon(reply(buildReply).ownership, "1.0");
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
  ["take", takeTaken, "taken", null],
  ["build", buildNotCloned, "not_cloned", null],
  // Jon was assigned the plan after the card was read: the assign named nobody as its owner, so the Library
  // refused it with the plan as it is now, which the card shows at once; nothing is sent again.
  ["assign", assignConflict, "conflict", "u_jon"],
] as const)("shows a refused %s in place on the card", async (action, fixture, code, ownerAfter) => {
  const d = daemon(UNASSIGNED);
  const call = { take: d.client.takePlan, build: d.client.buildFromBoard, assign: d.client.assignPlan }[action];
  call.mockImplementationOnce(async () => { throw refusal(fixture); });
  await board(d);
  const reads = d.client.doc.mock.calls.length;
  if (action === "assign") await handOver("assign");
  else press(action);
  const status = await within(card()).findByRole("status");
  expect(status.getAttribute("data-code")).toBe(code);
  expect(column()).toBe("approved");
  await waitFor(() => expect(owner().getAttribute("data-owner")).toBe(ownerAfter));
  expect(call).toHaveBeenCalledTimes(1);
  if (action === "assign") {
    expect(call).toHaveBeenCalledWith(DOC, "u_jon", { expectedOwner: UNOWNED });
    await waitFor(() => expect(d.client.doc.mock.calls.length).toBeGreaterThan(reads));    // and the card is read again
  }
  expect(within(card()).getByRole("status").getAttribute("data-code")).toBe(code);
});

it("keeps a refusal on the card when its re-read moves the card, on a board re-listed under a scope", async () => {
  const d = daemon(UNASSIGNED);
  d.state.account = { subject: "u_jon", org_id: "org_1" };
  // Priya claimed the build a moment before: the refusal names her, and the re-read shows her build.
  d.client.buildFromBoard.mockImplementationOnce(async () => {
    d.state.ownership = { ...reply(buildReply).ownership, can: { take: false, assign: false, build: false, release: false, admin_release: false } };
    throw refusal(buildClaimed);
  });
  await board(d);
  fireEvent.click(within(screen.getByRole("group", { name: "Scope" })).getByRole("button", { name: "Mine" }));
  await waitFor(() => expect(d.client.docs).toHaveBeenLastCalledWith(expect.objectContaining({ scope: "user" })));
  await waitFor(() => expect(column()).toBe("approved"));
  const listed = d.client.docs.mock.calls.length;

  press("build");
  await waitFor(() => expect(column()).toBe("building"));
  expect(d.client.docs.mock.calls.length).toBeGreaterThan(listed);
  const status = within(card()).getByRole("status");
  expect(status.getAttribute("data-code")).toBe("claimed");
  expect(owner().getAttribute("data-owner")).toBe("u_priya");

  // Once the plan changes again (Priya released it), the refusal no longer applies.
  d.state.ownership = { ...UNASSIGNED, last_release: { by: { id: "u_priya", name: "Priya" }, at: 1796000900, note: null, done: [], branches: [], reason: null } };
  act(() => libraryChanged());
  await waitFor(() => expect(column()).toBe("approved"));
  await waitFor(() => expect(within(card()).queryByRole("status")).toBeNull());
});

it("a scope picked from All waits for its own records rather than showing the old board", async () => {
  const d = daemon(UNASSIGNED);
  await board(d);
  d.client.doc.mockClear();
  d.client.doc.mockImplementation(() => new Promise(() => {}));
  fireEvent.click(within(screen.getByRole("group", { name: "Scope" })).getByRole("button", { name: "Mine" }));
  await waitFor(() => expect(d.client.doc).toHaveBeenCalled());
  expect(screen.queryByTestId("library-board")?.querySelector(`[data-doc="${DOC}"]`) ?? null).toBeNull();
});

it("a failed read of the daemon's API keeps a building card in Building", async () => {
  const d = daemon(reply(buildReply).ownership);
  await board(d);
  expect(column()).toBe("building");
  d.client.meta.mockRejectedValue(new DaemonError("failed", "down", 500));
  const reads = d.client.doc.mock.calls.length;
  act(() => libraryChanged());
  await waitFor(() => expect(d.client.doc.mock.calls.length).toBeGreaterThan(reads));
  await act(async () => {});
  expect(column()).toBe("building");
});

it("an unapproved plan's card shows no owner, only the actions its block allows", async () => {
  const d = daemon(block({ can: { take: false, assign: false, build: false, release: false, admin_release: true } }), "1.1", { ready: true, sign_offs: [] });
  render(<DocsView client={d.docsClient} queue={docQueue([])} />);
  await waitFor(() => expect(actions()).toEqual(["admin_release"]));
  expect(column()).not.toBe("approved");
  expect(card().querySelector("[data-field=owner]")).toBeNull();
  expect(card().hasAttribute("data-mine")).toBe(false);
  expect(card().querySelector("[data-field=ownership-actions] > span[data-state]")).toBeNull();
});

it("after the viewer switches org, the board still says what its requests met", async () => {
  const d = daemon(UNASSIGNED);
  d.client.takePlan.mockImplementationOnce(async () => { throw refusal(takeTaken); });
  await board(d);
  d.state.account = { ...ME, org_id: "org_2" };
  act(() => libraryChanged());
  press("take");
  expect((await within(card()).findByRole("status")).getAttribute("data-code")).toBe("taken");
});

it("a card action refused because nobody is signed in offers brindle's sign-in", async () => {
  const d = daemon(UNASSIGNED);
  const client = Object.assign(d.client, { accountLogin: vi.fn() });
  // The entitlement check refuses before the Library hears it, as for every Library action signed out.
  client.takePlan.mockImplementationOnce(async () => { throw new DaemonError("not_entitled", "Sign in", 402); });
  render(<StoreContext.Provider value={createAppStore()}><DocsView client={d.docsClient} queue={docQueue([])} /></StoreContext.Provider>);
  await waitFor(() => expect(card()?.querySelector("[data-field=owner]")).not.toBeNull());
  d.state.account = { ...ME, signed_in: false } as typeof ME;
  press("take");
  const status = await within(card()).findByRole("status");
  expect([status.getAttribute("data-code"), status.hasAttribute("data-signed-out")]).toEqual(["not_entitled", true]);
  expect(status.querySelector('[data-action="sign-in"]')).not.toBeNull();
});

it("names the server's build state, whatever its progress", () => {
  const claimed = reply(buildReply).ownership;
  expect(ownershipState({ ...claimed, build: { ...claimed.build!, merged: 0, total: 3 } })).toBe("claimed");
});

it("assigns through the teammate picker, and an admin releases with a reason", async () => {
  const d = daemon(block({}));
  // The first read of the teammates fails: the picker says so and reads again when asked.
  d.client.designPeople.mockImplementationOnce(async () => { throw new DaemonError("failed", "down", 500); });
  await board(d);
  press("assign");
  expect((await within(card()).findByRole("status")).getAttribute("data-state")).toBe("people-failed");
  press("people-reload");
  const picker = await within(card()).findByRole("combobox");
  await waitFor(() => expect(within(picker).getAllByRole("option").length).toBe(2));
  fireEvent.change(picker, { target: { value: "u_jon" } });
  press("assign-confirm");
  await waitFor(() => expect(owner().getAttribute("data-owner")).toBe("u_jon"));
  expect(d.client.assignPlan).toHaveBeenCalledWith(DOC, "u_jon", { expectedOwner: "u_priya" });

  cleanup();
  const admin = daemon(block({ owner: { id: "u_sam", name: "Sam", member: false, since: 1796000050 }, can: { admin_release: true } }));
  await board(admin);
  expect(owner().getAttribute("data-member")).toBe("false");
  press("admin_release");
  expect(card().querySelector<HTMLButtonElement>('[data-action="admin-release-confirm"]')!.disabled).toBe(true);
  fireEvent.change(within(card()).getByRole("textbox"), { target: { value: "Sam has left the team." } });
  press("admin-release-confirm");
  await waitFor(() => expect(owner().getAttribute("data-state")).toBe("unassigned"));
  expect(admin.client.adminReleasePlan).toHaveBeenCalledWith(DOC, "Sam has left the team.", "u_sam");
  expect(card().querySelector('[data-state="admin-reason"]')).not.toBeNull();
});

/* Ask for a release, or an assign to Jon through the picker, of the card's plan. */
async function handOver(action: "release" | "assign") {
  if (action === "release") return press("release");
  press("assign");
  const picker = await within(card()).findByRole("combobox");
  await waitFor(() => expect(within(picker).getAllByRole("option").length).toBe(2));
  fireEvent.change(picker, { target: { value: "u_jon" } });
  press("assign-confirm");
}
/* Who owns the plan once it went through: nobody after a release, Jon after an assign. */
const handedOver = (action: "release" | "assign") => (action === "release" ? null : "u_jon");

it.each([
  ["release", releaseTaskRunning, [DOC, { ...SHOWN, stopWorkers: true }]],
  ["assign", assignTaskRunning, [DOC, "u_jon", { ...SHOWN, stopWorkers: true }]],
] as const)("a %s refused while a task runs offers to stop the workers and send it again", async (action, fixture, sent) => {
  const d = daemon(block({}));
  const call = action === "release" ? d.client.releasePlan : d.client.assignPlan;
  call.mockImplementationOnce(async () => { throw refusal(fixture); });
  await board(d);
  await handOver(action);
  expect((await within(card()).findByRole("status")).getAttribute("data-code")).toBe("task_running");
  press(`${action}-stop-workers`);
  await waitFor(() => expect(owner().getAttribute("data-owner")).toBe(handedOver(action)));
  expect(call).toHaveBeenLastCalledWith(...sent);
});

it.each([
  ["release", "push", releaseUnpushed, [DOC, { ...SHOWN, push: true }]],
  ["release", "without", releaseUnpushed, [DOC, { ...SHOWN, push: false }]],
  ["assign", "push", assignUnpushed, [DOC, "u_jon", { ...SHOWN, push: true }]],
  ["assign", "without", assignUnpushed, [DOC, "u_jon", { ...SHOWN, push: false }]],
] as const)("a %s refused for unpushed work names the workers and sends it again on %s", async (action, choice, fixture, sent) => {
  const d = daemon(block({}));
  const call = action === "release" ? d.client.releasePlan : d.client.assignPlan;
  call.mockImplementationOnce(async () => { throw refusal(fixture); });
  await board(d);
  await handOver(action);
  const status = await within(card()).findByRole("status");
  expect([status.getAttribute("data-code"), status.getAttribute("data-workers")]).toEqual(["unpushed", "w2"]);
  expect(owner().getAttribute("data-owner")).toBe("u_priya");
  press(`${action}-${choice}`);
  await waitFor(() => expect(owner().getAttribute("data-owner")).toBe(handedOver(action)));
  expect(call).toHaveBeenLastCalledWith(...sent);
  expect(within(card()).queryByRole("status")).toBeNull();
});

it("a push that fails says so, and still offers to give the build up without the work", async () => {
  const d = daemon(block({}));
  d.client.releasePlan.mockImplementationOnce(async () => { throw refusal(releaseUnpushed); });
  // The daemon answers a failed git push with "unpushed" again, its message saying why.
  d.client.releasePlan.mockImplementationOnce(async () => {
    const e = refusal(releaseUnpushed);
    throw new DaemonError(e.code, "The session branch couldn't be pushed: rejected (non-fast-forward)", e.status);
  });
  await board(d);
  press("release");
  expect((await within(card()).findByRole("status")).hasAttribute("data-push")).toBe(false);
  press("release-push");
  await waitFor(() => expect(within(card()).getByRole("status").getAttribute("data-push")).toBe("failed"));
  expect(within(card()).getByRole("status").getAttribute("data-code")).toBe("unpushed");
  press("release-without");
  await waitFor(() => expect(owner().getAttribute("data-owner")).toBe(null));
  expect(d.client.releasePlan).toHaveBeenLastCalledWith(DOC, { ...SHOWN, push: false });
});

it("a choice after stopping the workers keeps what the first answer sent", async () => {
  const d = daemon(block({}));
  d.client.releasePlan.mockImplementationOnce(async () => { throw refusal(releaseTaskRunning); });
  d.client.releasePlan.mockImplementationOnce(async () => { throw refusal(releaseUnpushed); });
  await board(d);
  press("release");
  await within(card()).findByRole("status");
  press("release-stop-workers");
  await waitFor(() => expect(within(card()).getByRole("status").getAttribute("data-code")).toBe("unpushed"));
  press("release-without");
  await waitFor(() => expect(owner().getAttribute("data-state")).toBe("unassigned"));
  expect(d.client.releasePlan).toHaveBeenLastCalledWith(DOC, { ...SHOWN, stopWorkers: true, push: false });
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

it("the plan reader drops Build when a channel notice says a teammate took the last free part", async () => {
  const sam = { id: "u_sam", name: "Sam" };
  const part = { id: "index", title: "The index", after: [], state: "free" as const, ready: true, waits_on: [], can: {} };
  const open = block({ owner: null, can: { build: false }, parts: { rev: 3, items: [part], can: { build: true } } });
  const d = daemon(open, "1.1", { ready: true, sign_offs: [{ sub: "u_maya", rev: 3 }], features: ["plan_parts"] });
  const store = createAppStore();
  store.dispatch({ type: "chat_state", state: { on: true, org: ME.org_id, me: { sub: ME.subject }, conversations: [] } });
  render(<StoreContext.Provider value={store}><ReaderOwnership client={Object.assign(d.client, { takeParts: vi.fn() }) as unknown as DaemonClient} docId={DOC} /></StoreContext.Provider>);
  const strip = await screen.findByTestId("plan-ownership");
  await waitFor(() => expect(strip.querySelector('[data-action="build"]')).not.toBeNull());

  vi.useFakeTimers();
  try {
    d.state.ownership = { ...open, parts: { rev: 3, items: [{ ...part, state: "queued", holder: sam, since: 30 }], can: { build: false } } };
    act(() => store.dispatch({ type: "stream", message: {
      type: "event", kind: "chat.changed", id: 1, ts: 1, repo_root: null, root_id: null,
      agent_id: null, workspace_id: null, task_id: null,
      payload: { org: ME.org_id, what: "plan", conv: "c_search", doc: DOC },
    } }));
    await act(async () => { await vi.advanceTimersByTimeAsync(PLAN_EVENTS_SETTLE_MS); });
    expect(strip.isConnected).toBe(true);
    expect(strip.querySelector('[data-action="build"]')).toBeNull();
  } finally {
    vi.useRealTimers();
  }
});

it.each([
  // Released: nobody owns it, so the block alone wouldn't say the author's copy was taken; brindle closed it.
  ["taken", null, true],
  // brindle hasn't closed this machine's copy (it is still approved here): no banner, whatever the block says.
  ["approved", { id: "u_sam", name: "Sam", member: true, since: 1796000050 }, false],
] as const)("the reader's taken banner follows this machine's copy when it is %s", async (localState, planOwner, banner) => {
  const d = daemon(block({ owner: planOwner, can: { take: false, build: false, release: false, assign: false, admin_release: false } }));
  d.state.account = { subject: "u_maya", org_id: "org_1" };
  render(<ReaderOwnership client={d.docsClient} docId={DOC} localState={localState} />);
  const strip = await screen.findByTestId("plan-ownership");
  expect(strip.querySelector('[data-field="byline"]')).not.toBeNull();
  expect(within(strip).queryByRole("note")?.getAttribute("data-state") ?? null).toBe(banner ? "taken" : null);
});
