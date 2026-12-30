import { act, cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";
import type { DocRevisionComparison, Plan, PlanComparison, PlanDifference, PlanVersionAction, VisualDTO } from "../../../api/client";
import { atPhase, versionReply } from "../../../test/planSteps";
import type { PlanAsBuiltClient } from "./client";
import { PlanAsBuilt } from "./PlanAsBuilt";
import { PlanReader } from "./PlanReader";

afterEach(cleanup);

/* Comparing a building plan with the code and updating it to as-built (PlanAsBuilt.tsx says what
   each state shows). */

const difference = (id: string, more: Partial<PlanDifference> = {}): PlanDifference => ({
  id, section: "summary", kind: "different", plan_says: `${id}: one file`, code_does: `${id}: two files`, refs: ["src/a.py:12"], state: "open", ...more });
const comparison = (state: PlanComparison["state"], more: Partial<PlanComparison> = {}): PlanComparison => ({
  version: 1, state, turn: 4, asked_at: 1, reported_at: 2, differences: [], ...more });
const plan = (compared: PlanComparison | null): Plan => ({
  ...atPhase({ id: "v_plan", session: "boss", title: "Cloud workers", rev: 1, state: "approved", markdown: "…", lede: "", queued: 0, created_at: 1,
    split: [], decisions: [], threads: [], sections: [{ id: "summary", title: "Summary", markdown: "One file." }] }, "building"),
  comparison: compared });

function show(start: PlanComparison | null) {
  const calls: unknown[][] = [];
  const step = (name: string) => async (_id: string, ...args: unknown[]): Promise<PlanVersionAction> => {
    calls.push([name, ...args]);
    return versionReply(plan(start));
  };
  const revision = (rev: number, markdown: string): DocRevisionComparison["revision"] => ({ rev, lede: "",
    sections: [{ id: "summary", title: "Summary", kind: "markdown", markdown }], markdown, decisions: [], split: [] });
  const client: PlanAsBuiltClient = {
    comparePlan: step("compare"), choosePlanDifferences: step("choose"), updatePlanAsBuilt: step("update"),
    approvePlanAsBuilt: step("approve"),
    planAsBuiltChanges: async () => ({ revision: revision(2, "Two files."), previous: revision(1, "One file."), changes: [
      { section: "summary", before: { title: "Summary", markdown: "One file." }, after: { title: "Summary", markdown: "Two files." }, spans: [] }] }),
  };
  const props = { client, busy: false, run: async (_step: string, call: () => Promise<PlanVersionAction>) => { await call(); return true; } };
  const { rerender } = render(<PlanAsBuilt plan={plan(start)} {...props} />);
  return { calls, now: (next: PlanComparison) => rerender(<PlanAsBuilt plan={plan(next)} {...props} />) };
}
const press = (el: HTMLElement) => act(async () => { fireEvent.click(el); });
const row = (id: string) => within(document.querySelector<HTMLElement>(`[data-testid="plan-difference"][data-id="${id}"]`)!);

it("Compare is offered on a building version before anything was compared", async () => {
  const { calls } = show(null);
  await press(screen.getByTestId("plan-compare"));
  expect(calls).toEqual([["compare", 1, 0]]);
});

it("the choices go together once every open difference has one, and a newer report keeps those that still read the same", async () => {
  const { calls, now } = show(comparison("review", { differences: [difference("a"), difference("b"), difference("c", { state: "accepted", choice: "accept" })] }));
  const send = () => screen.getByTestId("plan-differences-send") as HTMLButtonElement;
  await press(row("a").getByTestId("plan-difference-fix"));
  fireEvent.change(row("a").getByTestId("plan-difference-note"), { target: { value: "Keep one file." } });
  expect(send().disabled).toBe(true);
  await press(row("b").getByTestId("plan-difference-accept"));
  expect(send().disabled).toBe(false);
  // The session reported again meanwhile: b reads differently, so accepting it no longer stands.
  now(comparison("review", { turn: 5, differences: [difference("a"), difference("b", { code_does: "b: none" })] }));
  expect(send().disabled).toBe(true);
  await press(row("b").getByTestId("plan-difference-fix"));
  await press(send());
  expect(calls).toEqual([["choose", 1, 5, [{ id: "a", choice: "fix", note: "Keep one file." }, { id: "b", choice: "fix" }]]]);
});

it("with the choices already sent the update starts, and a changed text is approved only after its changes are shown", async () => {
  const { calls, now } = show(comparison("review", { differences: [difference("a", { state: "accepted", choice: "accept" }), difference("b", { state: "fixed", choice: "fix" })] }));
  await press(screen.getByTestId("plan-differences-send"));
  now(comparison("proposed", { turn: 6, as_built_rev: 2 }));
  expect((await screen.findByTestId("plan-as-built-changes")).textContent).toContain("Two files.");
  await press(screen.getByTestId("plan-as-built-approve"));
  expect(calls).toEqual([["update", 1, 4], ["approve", 1, 6]]);
});

it("changes read for another text than the one on screen are dropped, and that text can't be approved", async () => {
  show(comparison("proposed", { turn: 6, as_built_rev: 3 }));      // the answer is for rev 2
  await screen.findByTestId("plan-as-built-reread");
  expect(screen.queryByTestId("plan-as-built-changes")).toBeNull();
  expect(screen.queryByTestId("plan-as-built-approve")).toBeNull();
});

describe("simpler flow", () => {
  it("one button sends the choices, saying whether it sends fixes or updates the plan", async () => {
    const { calls } = show(comparison("review", { differences: [difference("a")] }));
    const button = () => screen.getByTestId("plan-differences-send");
    await press(row("a").getByTestId("plan-difference-fix"));
    expect(button().dataset.state).toBe("fix");
    await press(row("a").getByTestId("plan-difference-accept"));
    expect(button().dataset.state).toBe("update");
    await press(button());
    expect(calls).toEqual([["choose", 1, 4, [{ id: "a", choice: "accept" }]]]);
  });

  it("offers no update once the code matches the plan, only another check", async () => {
    const { calls } = show(comparison("review", { differences: [difference("a", { state: "fixed", choice: "fix" })] }));
    expect(screen.queryByTestId("plan-differences-send")).toBeNull();
    await press(screen.getByTestId("plan-compare"));
    expect(calls).toEqual([["compare", 1, 4]]);
  });

  it.each([["comparing", "compare"], ["updating", "update"]] as const)("asks again while %s only when the session stopped", async (state, call) => {
    const { calls, now } = show(comparison(state));
    expect(screen.queryByTestId("plan-compare")).toBeNull();
    expect(screen.queryByTestId("plan-as-built-again")).toBeNull();
    now(comparison(state, { session_stopped: true }));
    await press(screen.getByTestId("plan-as-built-again"));
    expect(calls).toEqual([[call, 1, 4]]);
  });

  // "context" and "goals" make it a planning doc, whose bar is another one.
  it.each([[["summary"]], [["summary", "context", "goals", "proposed-design"]]])("an updated plan is approved from the bottom bar (sections %j)", async (ids) => {
    const shown: Plan = { ...plan(comparison("proposed", { turn: 6, as_built_rev: 2 })), sections: ids.map((id) => ({ id, title: id, markdown: "One file." })) };
    const visual: VisualDTO = { id: shown.id, session: "boss", title: shown.title, by: "supervisor", kind: "plan", rev: 1, kept: false, unread: false, created_at: 1 };
    const approved: unknown[][] = [];
    const revision = { rev: 2, lede: "", sections: [], markdown: "", decisions: [], split: [] };
    const reply = async () => versionReply(shown);
    const planningDoc = ids.length > 1;
    let read!: { answer(changes: DocRevisionComparison): void; fail(err: Error): void };
    const client = { visuals: async () => [visual], markVisualRead: async () => {}, plan: async () => shown, startPlanDraft: reply, discardPlanDraft: reply,
      planHistory: async () => ({ events: [{ id: "r1", kind: "revision", actor: "supervisor", at: 1, rev: 1, version: null }] }),
      planRevisionChanges: async () => ({ revision: { ...revision, rev: 1 }, previous: null, changes: [] }),
      comparePlan: reply, choosePlanDifferences: reply, updatePlanAsBuilt: reply, planAsBuiltChanges: () => new Promise((answer, fail) => { read = { answer, fail }; }),
      approvePlanAsBuilt: async (...args: unknown[]) => { approved.push(args); return versionReply(shown); } } as unknown as Parameters<typeof PlanReader>[0]["client"];
    let returned = false;
    render(<PlanReader client={client} visual={visual} onBack={() => { returned = true; }} onChanged={() => {}} />);
    const footer = within(await screen.findByTestId("plan-verdict"));
    const buttons = () => footer.queryAllByRole<HTMLButtonElement>("button");
    const approve = () => footer.queryByTestId<HTMLButtonElement>("plan-as-built-approve");
    // While the changes load the actions hold their place, disabled. Only a planning doc has Back.
    expect(approve()?.disabled).toBe(true);
    const back = buttons().filter((b) => !b.disabled);
    expect(back).toHaveLength(planningDoc ? 1 : 0);
    // Back is the same button at the end of the bar whatever the actions beside it do.
    const checkBack = async () => {
      if (!planningDoc) return;
      expect(buttons().at(-1)).toBe(back[0]);
      returned = false;
      await press(back[0]!);
      expect(returned).toBe(true);
    };
    await checkBack();
    // A failed read is said in the bar, with its Try again, not up in the page where it can be scrolled away.
    await act(async () => read.fail(new Error("unavailable")));
    expect(footer.queryByRole("alert")).not.toBeNull();
    expect(approve()).toBeNull();
    await checkBack();
    await press(footer.getByTestId("plan-as-built-reread"));
    expect(approve()?.disabled).toBe(true);
    await checkBack();
    const loading = buttons();
    await act(async () => read.answer({ revision, previous: revision, changes: [] }));
    expect(buttons()).toEqual(loading);
    expect(approve()?.disabled).toBe(false);
    await checkBack();
    if (planningDoc) {
      await press(screen.getByTestId("plan-rev"));
      expect(screen.queryByTestId("plan-page")).toBeNull();
      expect(buttons()).toEqual(back);
      await checkBack();
      await press(screen.getByTestId("plan-rev"));
      await act(async () => read.answer({ revision, previous: revision, changes: [] }));
    }
    await screen.findByTestId("plan-as-built-changes");
    await press(within(screen.getByTestId("plan-verdict")).getByTestId("plan-as-built-approve"));
    expect(approved).toEqual([["v_plan", 1, 6]]);
  });

  it.each([["approved", "as-built", null], ["building", "as-built", 3], ["shipped", "shipped", 3], ["shipped", "shipped", null]] as const)("an as-built version of a %s plan reads %s (built at %s)", async (phase, stage, built_at) => {
    const base = atPhase({ ...plan(null), state: "approved" }, phase);
    const built = { ...base.version!, as_built: true, as_built_commit: "abc1234def", built_at };
    const shown: Plan = { ...base, version: built, versions: [built] };
    const visual: VisualDTO = { id: shown.id, session: "boss", title: shown.title, by: "supervisor", kind: "plan", rev: 1, kept: false, unread: false, created_at: 1 };
    const client = { visuals: async () => [visual], markVisualRead: async () => {}, plan: async () => shown,
      startPlanDraft: async () => versionReply(shown), discardPlanDraft: async () => versionReply(shown) } as unknown as Parameters<typeof PlanReader>[0]["client"];
    const { container } = render(<PlanReader client={client} visual={visual} onBack={() => {}} onChanged={() => {}} />);
    await screen.findByTestId("plan-version");
    expect(container.querySelector("[data-stage]")?.getAttribute("data-stage")).toBe(stage);
    // A version nobody built is not shown as a started build.
    expect(!!screen.queryByTestId("plan-board-progress")).toBe(built_at !== null);
    // Nor is its sharing closed as a build's is.
    expect(container.querySelector('[role="dialog"][aria-label="Share"]')?.getAttribute("data-state") === "building").toBe(built_at !== null);
  });
});
