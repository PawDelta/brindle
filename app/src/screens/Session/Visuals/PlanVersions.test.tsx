import { act, cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, expect, it } from "vitest";
import type { Plan, PlanVersion, PlanVersionAction, VisualDTO } from "../../../api/client";
import { atPhase, versionReply, versionSteps } from "../../../test/planSteps";
import type { VisualsClient } from "./client";
import { PlanReader } from "./PlanReader";

afterEach(cleanup);

/* A plan's drafts and versions in the reader (docs/design/plan-versions.md): on a plan others must
   approve each step is its own press (a plan nobody else approves: PlanSolo.test.tsx), Build only
   on the latest version, and an earlier version only read. */

const visual: VisualDTO = { id: "v_plan", session: "boss", title: "Presets", by: "supervisor", kind: "plan", rev: 1, kept: false, unread: false, created_at: 1 };
const visuals: VisualsClient = {
  visuals: async () => [visual], answerVisual: async () => visual, dismissVisual: async () => visual,
  keepVisual: async () => visual, unkeepVisual: async () => visual, markVisualRead: async () => {},
};
const base = (rev = 1, text = "Workers run here."): Plan => ({ id: visual.id, session: "boss", title: "Cloud workers", rev, state: "open", markdown: "…", lede: "",
  queued: 0, created_at: 1, split: [], decisions: [], threads: [], needs_approvers: true, sections: [{ id: "summary", title: "Summary", markdown: text }] });

/* A reader over a plan the steps move along: `next` says what each step leaves. */
function reader(start: Plan, next: (call: string, plan: Plan) => Plan = (_, plan) => plan, more: object = {}) {
  let plan = start;
  const calls: string[] = [];
  const steps = versionSteps(() => plan, calls);
  const moved = <A extends unknown[]>(step: (...args: A) => Promise<PlanVersionAction>) => async (...args: A) => {
    await step(...args);
    plan = next(calls[calls.length - 1], plan);
    return versionReply(plan);
  };
  const client = {
    ...visuals, plan: async () => plan, decidePlan: async () => plan,
    commentPlan: async () => plan, replyPlan: async () => plan, resolvePlanThread: async () => plan, suggestPlan: async () => plan,
    acceptPlanSuggestion: async () => plan, rejectPlanSuggestion: async () => plan, editPlan: async () => plan, confirmPlan: async () => plan,
    askPlanApproval: moved(steps.askPlanApproval), approvePlanVersion: moved(steps.approvePlanVersion), buildPlanVersion: moved(steps.buildPlanVersion),
    startPlanDraft: moved(steps.startPlanDraft), discardPlanDraft: moved(steps.discardPlanDraft),
    ...more,
  };
  return { client, calls, now: () => plan };
}
const press = (testid: string) => act(async () => fireEvent.click(screen.getByTestId(testid)));
const shown = () => screen.getByTestId("plan-version").dataset;

it("a draft is asked for approval, then approved and built as separate presses, Build only once approved", async () => {
  const { client, calls } = reader(atPhase(base(), "draft"), (call, plan) =>
    call.startsWith("ask") ? atPhase(plan, "asking") : call.startsWith("approve") ? atPhase(plan, "approved") : { ...atPhase(plan, "building"), state: "approved" });
  render(<PlanReader client={client} visual={visual} onBack={() => {}} onChanged={() => {}} />);
  await screen.findByTestId("plan-ask");
  expect(shown().state).toBe("draft");
  expect(screen.queryByTestId("plan-build")).toBeNull();
  expect(screen.queryByTestId("plan-approve")).toBeNull();
  await press("plan-ask");
  expect(calls).toEqual(["ask 1"]);
  expect(shown().version).toBe("1");
  expect(screen.queryByTestId("plan-build")).toBeNull();
  await press("plan-approve");
  expect(calls).toEqual(["ask 1", "approve 1"]);    // approving built nothing
  expect(shown().state).toBe("approved");
  await press("plan-build");
  expect(calls).toEqual(["ask 1", "approve 1", "build 1"]);
});

it("a shipped plan's text is frozen: choosing Editing starts a new draft, and there is no step to take", async () => {
  const { client, calls } = reader({ ...atPhase(base(), "shipped"), state: "approved" });
  render(<PlanReader client={client} visual={visual} onBack={() => {}} onChanged={() => {}} />);
  await screen.findByTestId("plan-version");
  expect(shown().state).toBe("shipped");
  for (const step of ["plan-ask", "plan-approve", "plan-build"]) expect(screen.queryByTestId(step)).toBeNull();
  await act(async () => fireEvent.click(screen.getByRole("radio", { name: "Editing" })));
  expect(calls).toEqual(["draft"]);
});

it("Building paused offers both ways out: asking for the next version, or discarding the draft to resume the held one", async () => {
  const { client, calls } = reader(atPhase(base(4), "paused", 2), (call, plan) => call === "discard" ? { ...atPhase({ ...plan, paused: null }, "building", 2), state: "approved" } : plan);
  render(<PlanReader client={client} visual={visual} onBack={() => {}} onChanged={() => {}} />);
  const banner = await screen.findByTestId("plan-paused");
  expect(banner.getAttribute("role")).toBe("status");
  expect(banner.dataset.version).toBe("2");
  expect(banner.dataset.ways!.split(" ").sort()).toEqual(["build_next", "discard_draft"]);
  expect(screen.queryByTestId("plan-build")).toBeNull();
  await act(async () => fireEvent.click(within(banner).getByTestId("plan-paused-ask")));
  expect(calls).toEqual(["ask 4"]);
  await act(async () => fireEvent.click(within(screen.getByTestId("plan-paused")).getByTestId("plan-discard-draft")));
  expect(calls).toEqual(["ask 4", "discard"]);
  expect(screen.queryByTestId("plan-paused")).toBeNull();
  expect(shown().state).toBe("building");
  expect(screen.queryByTestId("plan-draft-kept-there")).toBeNull();
});

it("says so when a discarded draft could not be discarded at the Library", async () => {
  const resumed = (plan: Plan): Plan => ({ ...atPhase({ ...plan, paused: null }, "building", 2), state: "approved" });
  let plan = atPhase(base(4), "paused", 2);
  const { client } = reader(plan, undefined, {
    plan: async () => plan,
    discardPlanDraft: async () => { plan = resumed(plan); return { ...versionReply(plan), library_draft_kept: true }; },
  });
  render(<PlanReader client={client} visual={visual} onBack={() => {}} onChanged={() => {}} />);
  const banner = await screen.findByTestId("plan-paused");
  await act(async () => fireEvent.click(within(banner).getByTestId("plan-discard-draft")));
  expect(screen.getByTestId("plan-draft-kept-there")).toBeTruthy();
});

it("an earlier version opens read-only with its own approval number", async () => {
  const latest = atPhase(base(3, "Workers run on the customer's machine."), "approved", 2);
  const plan: Plan = { ...latest, versions: [...latest.versions!, { version: 1, rev: 2, state: "archived", latest: false, draft: false }] };
  const asked: number[] = [];
  const v1: PlanVersion = { plan_id: plan.id, version: 1, rev: 2, state: "archived", latest: false, draft: false, lede: "", markdown: "…", decisions: [], split: [],
    sections: [{ id: "summary", title: "Summary", markdown: "Workers run here." }] };
  const { client } = reader(plan, undefined, { planVersion: async (_id: string, n: number) => { asked.push(n); return v1; }, cancelPlan: async () => plan });
  const view = render(<PlanReader client={client} visual={visual} onBack={() => {}} onChanged={() => {}} />);
  await screen.findByTestId("plan-build");
  // The latest version can be edited (which starts a draft); the archived one can't.
  const editing = () => screen.getByRole<HTMLButtonElement>("radio", { name: "Editing" });
  expect(editing().disabled).toBe(false);
  expect(screen.getByRole("button", { name: "More" })).toBeTruthy();    // Cancel planning
  fireEvent.click(screen.getByTestId("plan-version").closest("button")!);
  const options = screen.getAllByTestId("plan-version-option");
  expect(options.map((o) => o.dataset.version)).toEqual(["2", "1"]);    // newest first
  await act(async () => fireEvent.click(options[1]));
  const readOnly = () => {
    expect(shown().readonly).toBe("true");
    expect(shown().state).toBe("archived");
    expect(within(screen.getByTestId("plan-signoffs")).getByRole("heading").textContent).toMatch(/\b1\b/);
    expect(within(screen.getByRole("region", { name: "Summary" })).getByText("Workers run here.")).toBeTruthy();
    for (const step of ["plan-ask", "plan-approve", "plan-build", "plan-send-back"]) expect(screen.queryByTestId(step)).toBeNull();
    expect(editing().disabled).toBe(true);
    expect(screen.queryByRole("button", { name: "More" })).toBeNull();
  };
  readOnly();
  await press("plan-version-current");
  expect(shown().readonly).toBeUndefined();
  expect(screen.getByTestId("plan-build")).toBeTruthy();
  view.unmount();
  render(<PlanReader client={client} visual={visual} initialVersion={1} onBack={() => {}} onChanged={() => {}} />);
  await screen.findByTestId("plan-version-current");
  readOnly();
  expect(asked).toEqual([1, 1]);
});


it("a step's reply for a revision the reader has moved past is discarded", async () => {
  let plan = atPhase(base(1), "asking");
  let reply: (p: Plan) => void = () => {};
  const { client } = reader(plan, undefined, {
    plan: async () => plan,
    approvePlanVersion: () => new Promise<PlanVersionAction>((ok) => { reply = (p) => ok(versionReply(p)); }),
  });
  const view = render(<PlanReader client={client} visual={visual} onBack={() => {}} onChanged={() => {}} />);
  await screen.findByTestId("plan-approve");
  await press("plan-approve");
  // Revision 2 is read while revision 1's approval is out; its reply then lands, newer than what is
  // shown, but answering a request made on a revision the reader has left.
  plan = atPhase(base(2, "Workers run on the customer's machine."), "asking");
  await act(async () => view.rerender(<PlanReader client={client} visual={{ ...visual, rev: 2 }} onBack={() => {}} onChanged={() => {}} />));
  await act(async () => reply(atPhase(base(3), "approved")));
  expect(screen.getByTestId("plan-doc").dataset.revision).toBe("2");
  expect(shown().state).toBe("asking");
  expect(screen.queryByTestId("plan-build")).toBeNull();
  expect(screen.getByTestId("plan-approve")).toBeTruthy();
});

it("Build waits while the approved version's gate is shut, and goes once it opens", async () => {
  const gate = (state: "waiting" | "ready") => ({ state, reason: null, required: 1, signed: state === "ready" ? 1 : 0, waiting_on: [] });
  const { client, calls, now } = reader({ ...atPhase(base(), "approved"), gate: gate("waiting") });
  const view = render(<PlanReader client={client} visual={visual} onBack={() => {}} onChanged={() => {}} />);
  const build = await screen.findByTestId<HTMLButtonElement>("plan-build");
  expect(build.dataset.state).toBe("blocked");
  expect(build.disabled).toBe(true);
  await act(async () => fireEvent.click(build));
  expect(calls).toEqual([]);
  // Signed: the next read opens the gate, and Build is sent.
  Object.assign(now(), { gate: gate("ready") });
  await act(async () => view.rerender(<PlanReader client={client} visual={{ ...visual, rev: 2 }} onBack={() => {}} onChanged={() => {}} />));
  await press("plan-build");
  expect(calls).toEqual(["build 1"]);
});

it("editing starts a draft without an approval number and discarding returns to the frozen version", async () => {
  const suggestion: NonNullable<Plan["threads"]>[number] = { id: 1, kind: "suggestion", rev: 1, author: "supervisor", text: "Say where.", status: "open", at: 1, before: "here", after: "on the box",
    anchor: { kind: "text", section: "summary", start: 12, end: 16, quote: "here", state: "current" } };
  const asking = { ...atPhase(base(), "asking"), threads: [suggestion] };
  const { client, calls } = reader(asking, (call, plan) => call === "draft"
    ? { ...plan, rev: 2, phase: "draft", revisions: [{ rev: 2, author: "person", source: "draft", at: 2 }], versions: [{ version: null, rev: 2, state: "draft", draft: true }, ...asking.versions!] }
    // Discarded, the plan is its version again; the draft's revision stays in its history, as the engine keeps it.
    : call === "discard" ? { ...asking, revisions: plan.revisions } : plan);
  render(<PlanReader client={client} visual={visual} onBack={() => {}} onChanged={() => {}} />);
  await screen.findByTestId("plan-approve");
  const editing = () => screen.getByRole<HTMLButtonElement>("radio", { name: "Editing" });
  const thread = screen.getByTestId("thread-1");
  expect(within(thread).queryByRole("button", { name: "Accept" })).toBeNull();
  expect(within(thread).getByRole("button", { name: "Reject" })).toBeTruthy();
  await act(async () => fireEvent.click(editing()));
  expect(calls).toEqual(["draft"]);
  expect(shown().state).toBe("draft");
  expect(within(screen.getByTestId("plan-signoffs")).getByRole("heading").textContent).toMatch(/\bDraft\b/);
  expect(editing().getAttribute("aria-checked")).toBe("true");
  expect(within(screen.getByTestId("thread-1")).getByRole("button", { name: "Accept" })).toBeTruthy();
  await press("plan-discard-draft");
  expect(calls).toEqual(["draft", "discard"]);
  expect(shown().state).toBe("asking");
  expect(editing().getAttribute("aria-checked")).toBe("false");
});

it("a draft sent back after an approved version can be discarded, also while an earlier version's build is paused", async () => {
  const approved = atPhase(base(2), "approved", 2);
  const draft: Plan = { ...approved, rev: 3, updated_at: 5, state: "redirected", phase: "paused", paused: { version: 1, draft_rev: 3, ways_out: ["build_next"] },
    revisions: [{ rev: 3, author: "person", source: "draft", at: 2 }],
    versions: [{ version: null, rev: 3, state: "draft", draft: true }, ...approved.versions!] };
  const { client, calls } = reader(draft, (call, plan) => call === "discard"
    ? { ...approved, updated_at: 6, revisions: plan.revisions, paused: { version: 1, draft_rev: null, ways_out: ["build_next"] }, phase: "approved" } : plan);
  render(<PlanReader client={client} visual={visual} onBack={() => {}} onChanged={() => {}} />);
  expect((await screen.findByTestId("plan-paused")).dataset.ways).toBe("build_next");    // the banner has no discard of its own
  await press("plan-discard-draft");
  expect(calls).toEqual(["discard"]);
  expect(shown().state).toBe("approved");
  expect(screen.queryByTestId("plan-discard-draft")).toBeNull();

  // An engine that doesn't date its answers: the reopened plan couldn't be told from the draft, so it isn't offered.
  cleanup();
  render(<PlanReader client={reader({ ...draft, updated_at: undefined }, (_call, plan) => plan).client} visual={visual} onBack={() => {}} onChanged={() => {}} />);
  await screen.findByTestId("plan-paused");
  expect(screen.queryByTestId("plan-discard-draft")).toBeNull();
});

it("a version updated to the code says what it was checked against, offers no Build, and can be compared again", async () => {
  const approved = atPhase(base(3), "approved", 2);
  const built = { ...approved.version!, as_built: true, as_built_commit: "abc1234def", as_built_by: "boss", approved_by: "person", approved_at: 5 };
  let plan: Plan = { ...approved, version: built, versions: [built] };
  const asked: unknown[][] = [];
  const comparePlan = async (_id: string, version: number, turn: number) => {
    asked.push([version, turn]);
    plan = { ...plan, comparison: { version, turn: 1, state: "comparing", asked_at: 6 } };
    return versionReply(plan);
  };
  const { client } = reader(plan, undefined, { plan: async () => plan, comparePlan, choosePlanDifferences: comparePlan, updatePlanAsBuilt: comparePlan,
    planAsBuiltChanges: comparePlan, approvePlanAsBuilt: comparePlan });
  render(<PlanReader client={client} visual={visual} onBack={() => {}} onChanged={() => {}} />);
  expect((await screen.findByTestId("plan-as-built-record")).textContent).toContain("abc1234");
  expect(screen.getByTestId("plan-version").textContent).toContain("abc1234");
  expect(screen.queryByTestId("plan-build")).toBeNull();
  await press("plan-compare");
  expect(asked).toEqual([[2, 0]]);
  expect(screen.getByTestId("plan-as-built").dataset.state).toBe("comparing");
});
