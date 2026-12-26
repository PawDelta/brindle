import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, expect, it } from "vitest";
import { DaemonClient, type PlanReviewerChoice } from "../../api/client";
import { DaemonContext } from "../../api/context";
import type { PlanGateRowDTO, SharePersonDTO } from "../../api/schema";
import { createAppStore } from "../../store/store";
import { StoreContext } from "../../store/useStore";
import { atPhase } from "../../test/planSteps";
import { ShelfDetail, type ShelfItem } from "./ShelfDetail";

afterEach(cleanup);

const item: ShelfItem = {
  kind: "waiting_approval", reason: "Approval requested", detail: "Audit log export",
  waiting_approval: {
    plan: "audit", version: 2, holding_up: "3 queued tasks",
    waiting_on: [{ sub: "ana", name: "Ana" }], approved_by: [{ sub: "chen", name: "Chen" }],
  },
};
const person = (id: string, display_name: string, on_plan_role?: SharePersonDTO["on_plan_role"]): SharePersonDTO => ({
  id, display_name, on_plan_role, on_plan: !!on_plan_role, email: `${id}@example.test`, role: "member", teams: [],
});

function openShelf() {
  const reviewers: PlanGateRowDTO[] = [
    { sub: "ana", required: true, status: "waiting" },
    { sub: "chen", required: true, status: "signed_off" },
    { sub: "bo", required: false, status: "waiting" },
  ];
  const plan = atPhase({
    id: "audit", session: "session", title: "Audit log export", rev: 4, state: "open",
    markdown: "", lede: "", queued: 3, created_at: 1, split: [], decisions: [], sections: [],
    gate: { state: "waiting", required: 2, signed: 1, reviewers },
  }, "asking", 2);
  const library = {
    plan,
    writes: 0,
    denied: false,
    preservedOnWrite: undefined as PlanGateRowDTO | undefined,
    lastReviewersRequest: undefined as {
      reviewers: PlanReviewerChoice[];
      expected_version?: number;
      expected_reviewers?: PlanReviewerChoice[];
    } | undefined,
  };
  const client = new DaemonClient({ baseUrl: "http://daemon.test", token: "test", fetch: async (url, init) => {
    const request = new URL(String(url));
    switch (request.pathname) {
      case "/v1/plans/audit/people": {
        const shared = [person("ana", "Ana", "required"), person("chen", "Chen", "required"), person("bo", "Bo", "optional"),
          person("author", "Original author", "author")];
        // For an org member, the directory fallback marks everyone as off-plan.
        const members = [...shared.slice(0, 3).map(({ id, display_name }) => person(id, display_name)),
          person("owner", "Current owner"), person("sam", "Sam")];
        return Response.json({ people: request.searchParams.get("include_unshared") === "true" ? members : shared });
      }
      case "/v1/plans/audit/sync":
        return library.denied
          ? Response.json({ error: { code: "policy_denied", message: "The team policy refused this plan." } }, { status: 403 })
          : Response.json(library.plan);
      case "/v1/plans/audit/reviewers": {
        library.writes++;
        const body: {
          reviewers: PlanReviewerChoice[];
          expected_version?: number;
          expected_reviewers?: PlanReviewerChoice[];
        } = JSON.parse(String(init?.body));
        library.lastReviewersRequest = body;
        const next: PlanGateRowDTO[] = [
          ...body.reviewers.map(({ sub, required }) => ({
            sub, required, status: library.plan.gate?.reviewers?.find((row) => row.sub === sub)?.status ?? "waiting",
          })),
          ...(library.preservedOnWrite ? [library.preservedOnWrite] : []),
        ];
        library.plan = { ...library.plan, gate: { ...library.plan.gate!, reviewers: next } };
        return Response.json(library.plan);
      }
      case "/v1/plans/audit/versions/2/withdraw": {
        library.writes++;
        library.plan = atPhase({ ...library.plan, gate: null }, "draft");
        return Response.json({ plan_id: plan.id, version: 2, phase: "draft", changed: true, plan: library.plan });
      }
      default:
        throw new Error(`Unexpected route ${String(url)}`);
    }
  } });
  const store = createAppStore();
  store.dispatch({ type: "account", account: { signed_in: true, subject: "owner", org_id: "org" } });
  render(<StoreContext.Provider value={store}>
    <DaemonContext.Provider value={client}>
      <ShelfDetail item={item} ctx={{ goTo: () => undefined, repo: () => null, sessionTitle: () => null }} />
    </DaemonContext.Provider>
  </StoreContext.Provider>);
  return library;
}

it("replaces a waiting approver and preserves the other reviewers and their approvals", async () => {
  const library = openShelf();
  expect(screen.getByText(item.waiting_approval.holding_up!)).toBeTruthy();
  fireEvent.click(screen.getByRole("button", { name: "Change approver" }));
  const sam = await screen.findByRole("button", { name: "Sam" });
  expect(screen.queryByRole("button", { name: /^(Ana|Chen|Bo|Current owner)$/ })).toBeNull();
  await act(async () => fireEvent.click(sam));

  expect(screen.getByRole("status")).toBeTruthy();
  expect(library.lastReviewersRequest).toEqual({
    reviewers: [
      { sub: "sam", required: true },
      { sub: "chen", required: true },
      { sub: "bo", required: false },
    ],
    expected_version: 2,
    expected_reviewers: [
      { sub: "ana", required: true },
      { sub: "chen", required: true },
      { sub: "bo", required: false },
    ],
  });
  expect(library.plan.gate?.reviewers).toEqual([
    { sub: "sam", required: true, status: "waiting" },
    { sub: "chen", required: true, status: "signed_off" },
    { sub: "bo", required: false, status: "waiting" },
  ]);
});

it("returns the asking version to draft before reporting the withdrawal", async () => {
  const library = openShelf();
  fireEvent.click(screen.getByRole("button", { name: "Withdraw" }));
  expect(screen.queryByRole("status")).toBeNull();

  await screen.findByRole("status");
  expect(library.plan.phase).toBe("draft");
  expect(screen.queryByRole("button", { name: "Withdraw" })).toBeNull();
});

it("does not replace a reviewer who answered while the picker was open", async () => {
  const library = openShelf();
  fireEvent.click(screen.getByRole("button", { name: "Change approver" }));
  const sam = await screen.findByRole("button", { name: "Sam" });
  const gate = library.plan.gate!;
  library.plan = { ...library.plan, gate: { ...gate, state: "ready", signed: 2,
    reviewers: gate.reviewers?.map((row) => row.sub === "ana" ? { ...row, status: "signed_off" } : row) } };

  await act(async () => fireEvent.click(sam));

  expect(screen.getByRole("alert")).toBeTruthy();
  expect(library.writes).toBe(0);
  expect(library.plan.gate?.reviewers?.some((row) => row.sub === "ana" && row.status === "signed_off")).toBe(true);
});

it("does not overwrite an optional reviewer added while the picker was open", async () => {
  const library = openShelf();
  fireEvent.click(screen.getByRole("button", { name: "Change approver" }));
  const sam = await screen.findByRole("button", { name: "Sam" });
  const gate = library.plan.gate!;
  const reviewers: PlanGateRowDTO[] = [...gate.reviewers!, { sub: "pat", required: false, status: "waiting" }];
  library.plan = { ...library.plan, gate: { ...gate, reviewers } };

  await act(async () => fireEvent.click(sam));

  expect(screen.getByRole("alert")).toBeTruthy();
  expect(library.writes).toBe(0);
});

it("confirms the replacement when an unrelated reviewer added concurrently is preserved in the response", async () => {
  const library = openShelf();
  fireEvent.click(screen.getByRole("button", { name: "Change approver" }));
  const sam = await screen.findByRole("button", { name: "Sam" });
  library.preservedOnWrite = { sub: "pat", required: false, status: "waiting" };

  await act(async () => fireEvent.click(sam));

  expect(screen.getByRole("status")).toBeTruthy();
  expect(screen.queryByRole("alert")).toBeNull();
  expect(library.plan.gate?.reviewers).toEqual([
    { sub: "sam", required: true, status: "waiting" },
    { sub: "chen", required: true, status: "signed_off" },
    { sub: "bo", required: false, status: "waiting" },
    { sub: "pat", required: false, status: "waiting" },
  ]);
});

it("leaves a request in place when policy denies the withdrawal recheck", async () => {
  const library = openShelf();
  library.denied = true;
  fireEvent.click(screen.getByRole("button", { name: "Withdraw" }));

  await screen.findByRole("alert");
  expect(screen.queryByRole("status")).toBeNull();
  expect(library.plan.phase).toBe("asking");
  expect(library.writes).toBe(0);
});
