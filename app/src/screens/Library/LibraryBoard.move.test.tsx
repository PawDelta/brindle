/* Marking a shared plan shipped by hand from its Library card, with the daemon mocked at the client
   boundary. Asserts state and roles, never wording. */

import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { DaemonError, type AnalysisDoc, type DaemonClient } from "../../api/client";
import type { PlanOwnershipDTO, PlanOwnershipReplyDTO } from "../../api/schema";
import { libraryChanged } from "../../store/libraryReader";
import { createAppStore } from "../../store/store";
import { StoreContext } from "../../store/useStore";
import { DocsView, type DocsClient } from "../Knowledge/DocsView";
import { docQueue } from "./libraryStages";
import buildReply from "../../../../tests/fixtures/plan_ownership/local/build.reply.json";
import takeReply from "../../../../tests/fixtures/plan_ownership/local/take.reply.json";

const DOC = "doc_plan1";
const OWNED = (takeReply.body as unknown as PlanOwnershipReplyDTO).ownership;
const block = (o: Partial<PlanOwnershipDTO>): PlanOwnershipDTO => ({ ...OWNED, ...o });
const NOTHING = { take: false, assign: false, build: false, release: false, admin_release: false };
const APPROVED = block({ moved: null, can: { ...NOTHING, move: ["shipped"] } });
const SHIPPED = block({ moved: { stage: "shipped", by: { id: "u_maya", name: "Maya" }, at: 1796000100 }, can: { ...NOTHING, move: ["approved"] } });
const docs: AnalysisDoc[] = [{ id: DOC, title: "Offline mode for the reader", updated_at: 900, can_edit: true }];

beforeEach(() => localStorage.setItem("brindle.library.view", "board"));
afterEach(() => {
  cleanup();
  localStorage.clear();
});

const BUILD = (buildReply.body as unknown as PlanOwnershipReplyDTO).ownership.build!;
const BUILDING = block({ build: BUILD, moved: null, can: { ...NOTHING, move: ["shipped"] } });

/* `back`: where the Library puts the plan when Shipped is undone or it is built again. */
function daemon(start: PlanOwnershipDTO, design: object = {}, back = APPROVED) {
  const state = { ownership: start, rev: 3 };
  const client = {
    docs: vi.fn(async () => ({ docs: docs.map((d) => ({ ...d })) })),
    doc: vi.fn(async (id: string) => ({ ...docs.find((d) => d.id === id), files: [], mentions: [], shared_with: [],
      design: { rev: state.rev, ready: true, sign_offs: [{ sub: "u_maya", rev: state.rev }], ownership: state.ownership, ...design } })),
    docScopes: async () => ({ scopes: [] }),
    docResults: async () => ({ days: 30, minimum: 5, enough: false, briefed: 0, large: 0, compared: 0, similar: 0, with_brief: null, without_brief: null }),
    meta: async () => ({ api_version: "1.1" }),
    account: async () => ({ signed_in: true, subject: "u_priya", org_id: "org_1" }),
    takePlan: vi.fn(),
    buildFromBoard: vi.fn(async (_id: string, rev: number) => {
      if (rev !== state.rev) throw new DaemonError("conflict", "a newer version", 409);
      return { ownership: (state.ownership = back) };
    }),
    assignPlan: vi.fn(),
    releasePlan: vi.fn(),
    adminReleasePlan: vi.fn(),
    designPeople: vi.fn(),
    movePlan: vi.fn(async (_id: string, to: "approved" | "shipped", expected?: string, rev?: number | null) => {
      const { moved, build } = state.ownership;
      if (to === "shipped" && rev == null) throw new Error("the card named no version");
      const newer = rev != null && rev < state.rev;
      if (newer || expected !== (moved ? "shipped" : build ? "building" : "approved")) throw new DaemonError("conflict", "it moved", 409);
      state.ownership = to === "shipped" ? SHIPPED : back;
      return { ownership: state.ownership };
    }),
  };
  return { state, client, docsClient: client as unknown as DocsClient & DaemonClient };
}

const card = () => screen.getByTestId("library-board").querySelector<HTMLElement>(`article:has([data-doc="${DOC}"])`)!;
const column = () => card()?.closest("section[data-column]")?.getAttribute("data-column");
const press = (action: string) => fireEvent.click(card().querySelector(`[data-action="${action}"]`)!);
async function board(d: ReturnType<typeof daemon>) {
  render(<DocsView client={d.docsClient} queue={docQueue([])} />);
  await waitFor(() => expect(card()?.querySelector("[data-field=owner]")).not.toBeNull());
}

it("marks a card shipped, naming who did, and moves it back to Approved", async () => {
  const d = daemon(APPROVED);
  await board(d);
  expect(column()).toBe("approved");

  press("move-shipped");
  await waitFor(() => expect(column()).toBe("shipped"));
  expect(card().querySelector("[data-field=shipped-by]")!.getAttribute("data-by")).toBe("u_maya");

  press("move-approved");
  await waitFor(() => expect(column()).toBe("approved"));
  expect(card().querySelector("[data-field=shipped-by]")).toBeNull();
});

it("puts a built plan back in Building when Shipped is undone", async () => {
  const d = daemon({ ...BUILDING, moved: SHIPPED.moved, can: SHIPPED.can }, {}, BUILDING);
  await board(d);
  expect(column()).toBe("shipped");

  press("move-approved");
  await waitFor(() => expect(column()).toBe("building"));
});

it.each([
  ["marked by a person", { moved: SHIPPED.moved }],
  ["by an older record, on its build alone", { moved: null, build: { ...BUILD, rev: 1, state: "shipped" as const } }],
])("builds the newest approved version of a plan shipped %s, not the one that was built", async (_how, mark) => {
  const shipped = { ...BUILDING, build: { ...BUILD, rev: 1 }, ...mark, can: { ...NOTHING, build: true } };
  await board(daemon(shipped, {}, BUILDING));
  expect(column()).toBe("shipped");

  press("build");
  await waitFor(() => expect(column()).toBe("building"));
});

it("doesn't ship a version approved after the card was read", async () => {
  const d = daemon(APPROVED);
  await board(d);
  d.state.rev = 4;
  press("move-shipped");
  await waitFor(() => expect(card().querySelector("[data-state=refused]")?.getAttribute("data-code")).toBe("conflict"));
  expect(column()).toBe("approved");
});

it("shows a card moved back elsewhere where the Library has it, not where this card last moved it", async () => {
  const d = daemon(APPROVED);
  await board(d);
  const reads = d.client.doc.mock.calls.length;
  press("move-shipped");
  await waitFor(() => expect(d.client.doc.mock.calls.length).toBeGreaterThan(reads));    // read again, as Shipped
  await act(async () => {});
  expect(column()).toBe("shipped");

  d.state.ownership = APPROVED;    // moved back from the plan reader, or by a teammate
  act(() => libraryChanged());
  await waitFor(() => expect(column()).toBe("approved"));
});

it("shows a teammate's as-built plan as built, with no Build, and a built one still in Building", async () => {
  const can = { ...NOTHING, build: true, release: true };
  // Nobody signs an as-built version, and this machine has no copy of the plan: only the Library's design says it.
  await board(daemon(block({ moved: null, can }), { sign_offs: [], as_built: true }));
  expect(column()).toBe("approved");
  expect(card().querySelector("[data-as-built]")).not.toBeNull();
  expect(card().querySelector("[data-action=release]")).not.toBeNull();
  expect(card().querySelector("[data-action=build]")).toBeNull();
  cleanup();

  await board(daemon(block({ moved: null, build: BUILD, can }), { sign_offs: [], as_built: true }));
  expect(column()).toBe("building");
  expect(card().querySelector("[data-action=build]")).toBeNull();
});

it("offers no move, and no empty footer, when the viewer may not move the card", async () => {
  await board(daemon(block({ ...SHIPPED, can: { ...NOTHING, move: [] } })));
  expect(column()).toBe("shipped");
  expect(card().querySelector("[data-field=ownership-actions]")).toBeNull();
});

it.each([
  ["its own row", (phase: "building" | "shipped") => ({ latest_version: 2, draft: { repo: "/r", session: "s", phase } })],
  ["its saved copy's row", (phase: "building" | "shipped") => ({ latest_version: 5, plan_version: 2, plan_phase: phase, copy_rev: 3 })],
])("marks a never-shared plan shipped, and moves it back, from %s", async (_row, row) => {
  let phase: "building" | "shipped" = "building";
  const d = daemon(block({ moved: null, can: { ...NOTHING, move: [] } }));
  d.client.docs.mockImplementation(async () => ({ docs: [{ ...docs[0], local_plan_id: "v_1", ...row(phase) }] }));
  const shipPlan = vi.fn(async (id: string, to: "approved" | "shipped", shown?: number) => {
    if (id !== "v_1" || (to === "shipped" && shown !== 2)) throw new Error("not the plan shown");
    phase = to === "shipped" ? "shipped" : "building";
  });
  render(<DocsView client={{ ...d.client, shipPlan } as unknown as DocsClient & DaemonClient} queue={docQueue([])} />);
  await waitFor(() => expect(column()).toBe("building"));

  press("ship-shipped");
  await waitFor(() => expect(column()).toBe("shipped"));
  press("ship-approved");
  await waitFor(() => expect(column()).toBe("building"));
});

it.each([
  ["has it marked shipped: its undo is the one that works", SHIPPED, { plan_phase: "building", plan_version: 2 }, "move-approved"],
  ["offers the mark", BUILDING, { plan_phase: "building", plan_version: 2 }, "move-shipped"],
  ["shares the copy with teammates, who would never see a mark made here", block({ build: BUILD, moved: null, can: { ...NOTHING, move: [] } }),
    { plan_phase: "building", plan_version: 2, scope: { kind: "user", id: "u_priya" }, scopes: [{ kind: "user", id: "u_priya" }, { kind: "group", id: "g1" }] }, null],
  ["offers a mark it would refuse on a copy teammates read, so neither is offered", BUILDING,
    { plan_phase: "building", plan_version: 2, copy_rev: 2, scopes: [{ kind: "group", id: "g1" }] }, null],
  ["offers the mark on a plan already marked here: only the undo here", BUILDING, { plan_phase: "shipped", plan_version: 2 }, "ship-approved"],
  ["offers a mark it would refuse, as the copy doesn't hold this version", BUILDING, { plan_phase: "building", plan_version: 2, copy_rev: undefined }, "ship-shipped"],
  ["offers a mark it would refuse, as the copy has a revision not saved from here", BUILDING, { plan_phase: "building", plan_version: 2, copy_rev: 2 }, "ship-shipped"],
])("offers one way to mark a saved copy when the Library %s", async (_when, ownership, row, action) => {
  const d = daemon(ownership);
  d.client.docs.mockImplementation(async () => ({ docs: [{ ...docs[0], local_plan_id: "v_1", copy_rev: 3, ...row } as AnalysisDoc] }));
  await board({ ...d, docsClient: { ...d.client, shipPlan: vi.fn() } as unknown as DocsClient & DaemonClient });

  const offered = [...card().querySelectorAll("[data-action^=move-], [data-action^=ship-]")].map((b) => b.getAttribute("data-action"));
  expect(offered).toEqual(action ? [action] : []);
});

it("offers no new mark on a saved copy the Library couldn't be asked about", async () => {
  const d = daemon(APPROVED);
  d.client.docs.mockImplementation(async () => ({ docs: [{ ...docs[0], local_plan_id: "v_1", plan_phase: "building", plan_version: 2 } as AnalysisDoc] }));
  d.client.doc.mockRejectedValue(new DaemonError("unavailable", "offline", 503));
  render(<DocsView client={{ ...d.client, shipPlan: vi.fn() } as unknown as DocsClient & DaemonClient} queue={docQueue([])} />);
  await waitFor(() => expect(d.client.doc).toHaveBeenCalled());
  await act(async () => {});

  expect(card()).toBeTruthy();
  expect(card().querySelector("[data-action=ship-shipped]")).toBeNull();
});

it.each(["listing", "saved copy"])("keeps the Library's Mark shipped off what it last read while the %s can't be read again", async (failing) => {
  const d = daemon(BUILDING);
  d.client.docs.mockImplementation(async () => ({ docs: [{ ...docs[0], local_plan_id: "v_1", plan_phase: "building", plan_version: 2, copy_rev: 3 } as AnalysisDoc] }));
  const store = createAppStore();
  render(<StoreContext.Provider value={store}>
    <DocsView client={{ ...d.client, shipPlan: vi.fn() } as unknown as DocsClient & DaemonClient} queue={docQueue([])} designReader={() => null} />
  </StoreContext.Provider>);
  const offered = () => !!card()?.querySelector("[data-action=move-shipped]:not(:disabled)");
  await waitFor(() => expect(offered()).toBe(true));

  let fail = (_: Error) => {};
  const pending = new Promise<never>((_, reject) => { fail = reject; });
  if (failing === "listing") d.client.docs.mockReturnValue(pending);
  else d.client.doc.mockReturnValue(pending);
  act(() => libraryChanged());
  expect(offered()).toBe(false);
  await act(async () => fail(new DaemonError("unavailable", "offline", 503)));
  await act(async () => {});
  expect(card()).toBeTruthy();
  expect(offered()).toBe(false);
});

it.each(["listing", "saved copy"])("offers no new mark from what it last read once the %s can't be read again", async (failing) => {
  const d = daemon(block({ build: BUILD, moved: null, can: { ...NOTHING, move: [] } }));
  d.client.docs.mockImplementation(async () => ({ docs: [{ ...docs[0], local_plan_id: "v_1", plan_phase: "building", plan_version: 2 } as AnalysisDoc] }));
  const store = createAppStore();
  render(<StoreContext.Provider value={store}>
    <DocsView client={{ ...d.client, shipPlan: vi.fn() } as unknown as DocsClient & DaemonClient} queue={docQueue([])} designReader={() => null} />
  </StoreContext.Provider>);
  const offered = () => !!card()?.querySelector("[data-action=ship-shipped]:not(:disabled)");
  await waitFor(() => expect(offered()).toBe(true));

  // Asked again and not answered yet: it may have been shared, or marked in the Library, since.
  let fail = (_: Error) => {};
  const pending = new Promise<never>((_, reject) => { fail = reject; });
  if (failing === "listing") d.client.docs.mockReturnValue(pending);
  else d.client.doc.mockReturnValue(pending);
  act(() => libraryChanged());
  expect(card()).toBeTruthy();
  expect(offered()).toBe(false);
  await act(async () => fail(new DaemonError("unavailable", "offline", 503)));
  await act(async () => {});
  expect(card()).toBeTruthy();
  expect(offered()).toBe(false);
});

it("offers no new mark on a saved copy the listing shows as private once reading it says it is shared", async () => {
  const d = daemon(block({ build: BUILD, moved: null, can: { ...NOTHING, move: [] } }));
  d.client.docs.mockImplementation(async () => ({ docs: [{ ...docs[0], local_plan_id: "v_1", plan_phase: "building", plan_version: 2 } as AnalysisDoc] }));
  const detail = d.client.doc.getMockImplementation()!;
  d.client.doc.mockImplementation(async (...args) => ({ ...(await detail(...args)), shared_with: [{ kind: "group", id: "g1" }] as never[] }));
  render(<DocsView client={{ ...d.client, shipPlan: vi.fn() } as unknown as DocsClient & DaemonClient} queue={docQueue([])} />);
  await waitFor(() => expect(column()).toBe("building"));
  await act(async () => {});

  expect(card().querySelector("[data-action=ship-shipped]")).toBeNull();
});

it("marks the plan whose version a saved copy's row shows, not another copy of it here", async () => {
  const d = daemon(block({ moved: null, can: { ...NOTHING, move: [] } }));
  const here: Record<string, "building" | "shipped"> = { v_1: "building", v_2: "building" };
  d.client.docs.mockImplementation(async () => ({ docs: [{ ...docs[0], local_plan_id: "v_1", shown_plan_id: "v_2", plan_phase: here.v_2, plan_version: 2, copy_rev: 3 } as AnalysisDoc] }));
  const shipPlan = vi.fn(async (id: string) => { here[id] = "shipped"; });
  render(<DocsView client={{ ...d.client, shipPlan } as unknown as DocsClient & DaemonClient} queue={docQueue([])} />);
  await waitFor(() => expect(card()?.querySelector("[data-action=ship-shipped]:not(:disabled)")).toBeTruthy());

  press("ship-shipped");
  await waitFor(() => expect(column()).toBe("shipped"));
  expect(here).toEqual({ v_1: "building", v_2: "shipped" });
});

it("offers no new mark on a draft's row whose saved copy may be shared", async () => {
  const d = daemon(APPROVED);
  let unchecked = false;
  d.client.docs.mockImplementation(async () => ({ docs: [{ ...docs[0], local_plan_id: "v_1", latest_version: 2,
    draft: { repo: "/r", session: "s", phase: "approved" }, copy_unchecked: unchecked } as AnalysisDoc] }));
  render(<DocsView client={{ ...d.client, shipPlan: vi.fn() } as unknown as DocsClient & DaemonClient} queue={docQueue([])} />);
  await waitFor(() => expect(card()?.querySelector("[data-action=ship-shipped]:not(:disabled)")).toBeTruthy());

  unchecked = true;
  act(() => libraryChanged());
  await waitFor(() => expect(card().querySelector("[data-action=ship-shipped]")).toBeNull());
});
