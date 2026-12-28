import { EditorView } from "@codemirror/view";
import { act, cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, expect, it } from "vitest";
import type { Plan, PlanVerdict, VisualDTO } from "../../../api/client";
import { atPhase, versionReply } from "../../../test/planSteps";
import type { VisualsClient } from "./client";
import { PlanReader } from "./PlanReader";

afterEach(cleanup);

/* A plan only the person approves takes one press to build; with others to approve it, the steps
   stay; and what they wrote but haven't sent is never built past. */

const visual: VisualDTO = { id: "v_plan", session: "boss", title: "Presets", by: "supervisor", kind: "plan", rev: 1, kept: false, unread: false, created_at: 1 };
const visuals: VisualsClient = {
  visuals: async () => [visual], answerVisual: async () => visual, dismissVisual: async () => visual,
  keepVisual: async () => visual, unkeepVisual: async () => visual, markVisualRead: async () => {},
};
const decision = (id: string, mine?: string): Plan["decisions"][number] =>
  ({ id, title: `Where ${id} lives`, mine, options: [{ id: "org", label: "Org policy" }, { id: "repo", label: "A file in each repo" }] });
const base: Plan = { id: visual.id, session: "boss", title: "Presets", rev: 1, state: "open", markdown: "…", lede: "",
  queued: 0, created_at: 1, split: [], decisions: [decision("d1", "org")], threads: [], sections: [{ id: "summary", title: "Summary", markdown: "Workers run here." }] };

function reader(plan: Plan) {
  const verdicts: PlanVerdict[] = [];
  const same = async () => plan;
  const step = async () => versionReply(plan);
  const client = {
    ...visuals, plan: same, commentPlan: same, replyPlan: same, resolvePlanThread: same, suggestPlan: same,
    acceptPlanSuggestion: same, rejectPlanSuggestion: same, editPlan: same, confirmPlan: same,
    askPlanApproval: step, approvePlanVersion: step, buildPlanVersion: step, discardPlanDraft: step,
    startPlanDraft: async () => versionReply({ ...atPhase({ ...plan, rev: 2 }, "draft") }),
    decidePlan: async (_id: string, verdict: PlanVerdict) => { verdicts.push(verdict); return plan; },
  };
  render(<PlanReader client={client} visual={visual} onBack={() => {}} onChanged={() => {}} />);
  return verdicts;
}
const press = (testid: string) => act(async () => fireEvent.click(screen.getByTestId(testid)));
const none = (...testids: string[]) => { for (const id of testids) expect(screen.queryByTestId(id)).toBeNull(); };

it.each(["draft", "asking"] as const)("a plan nobody else approves builds in one press from %s, with the recommendation picked", async (phase) => {
  const verdicts = reader(atPhase(base, phase));
  await screen.findByTestId("plan-approve-build");
  expect(screen.getByRole("radio", { name: /Org policy/ }).getAttribute("aria-checked")).toBe("true");
  none("plan-ask", "plan-approve", "plan-build");
  await press("plan-approve-build");
  expect(verdicts).toMatchObject([{ rev: 1, approved: true, picks: { d1: "org" } }]);
});

it("counts the decisions that still need a pick and builds with the one the person changes to", async () => {
  const verdicts = reader(atPhase({ ...base, decisions: [decision("d1", "org"), decision("d2")] }, "draft"));
  const button = await screen.findByTestId("plan-approve-build");
  expect(button.dataset.state).toBe("pick");
  await press("plan-approve-build");
  expect(verdicts).toEqual([]);
  const [first, second] = screen.getAllByRole("radio", { name: /A file in each repo/ });
  await act(async () => fireEvent.click(first));
  await act(async () => fireEvent.click(second));
  expect(button.dataset.state).toBe("ready");
  await press("plan-approve-build");
  expect(verdicts).toMatchObject([{ picks: { d1: "repo", d2: "repo" } }]);
});

it.each([
  ["a draft names a required reviewer", "draft", undefined, true, "plan-ask"],
  ["the version waits on a sign-off", "asking", "waiting", true, "plan-approve"],
  ["the gate is shut though no reviewer is named", "asking", "waiting", false, "plan-approve"],
] as const)("keeps the separate steps when %s", async (_, phase, state, needs, step) => {
  reader({ ...atPhase(base, phase), needs_approvers: needs, gate: state && { state, reason: null, required: needs ? 1 : 0, signed: 0, waiting_on: [] } });
  await screen.findByTestId(step);
  none("plan-approve-build");
});

// The suggestion's own send is the only action then, so neither a build nor Send back can drop it.
it("a suggestion still being typed offers neither a build nor Send back", async () => {
  reader(atPhase(base, "draft"));
  const words = (await screen.findByText("Workers run here.")).firstChild!;
  const range = document.createRange();
  range.setStart(words, 0);
  range.setEnd(words, 7);
  window.getSelection()!.removeAllRanges();
  window.getSelection()!.addRange(range);
  fireEvent.mouseUp(screen.getByTestId("plan-doc"));
  fireEvent.click(within(screen.getByRole("toolbar", { name: "For the highlighted text" })).getByRole("button", { name: "Suggest edit" }));
  const box = await screen.findByLabelText("Suggestion to Summary");
  const editor = EditorView.findFromDOM(box.closest<HTMLElement>(".cm-editor")!)!;
  await act(async () => editor.dispatch(editor.state.replaceSelection("Agents")));
  expect(within(screen.getByTestId("plan-verdict")).getByRole<HTMLButtonElement>("button", { name: "Send 1 suggestion" }).disabled).toBe(false);
  none("plan-approve-build", "plan-send-back");
  fireEvent.click(screen.getByRole("button", { name: "Discard all" }));    // or the next reader restores it
});

// An approved version takes no verdict, so sending back from it goes on a new draft (rev 2).
it.each([["draft", 1, "plan-approve-build"], ["approved", 2, "plan-build"]] as const)("an unsent comment on a %s plan makes Send back the action and leaves its step disabled", async (phase, rev, step) => {
  const comment: NonNullable<Plan["threads"]>[number] = { id: 1, kind: "comment", rev: 1, author: "person", text: "Say where.", status: "open", at: 1,
    anchor: { kind: "text", section: "summary", start: 12, end: 16, quote: "here", state: "current" } };
  const verdicts = reader(atPhase({ ...base, threads: [comment] }, phase));
  const sendBack = await screen.findByTestId<HTMLButtonElement>("plan-send-back");
  const blocked = await screen.findByTestId<HTMLButtonElement>(step);
  expect(blocked.disabled).toBe(true);
  expect(blocked.dataset.state).toBe("blocked");
  expect(screen.getByTestId("plan-next").textContent).toContain("Send what you wrote back");
  expect(sendBack.disabled).toBe(false);
  await press("plan-send-back");
  expect(verdicts).toMatchObject([{ approved: false, rev }]);
});

// A solo Library plan: the reader's one press decides it when nobody else is owed a sign-off.
it("Library approval: an open asking version with nobody else to approve offers one press, Approve and build", async () => {
  const plan: Plan = { ...base, rev: 7, needs_approvers: false, queued: 1,
    gate: { state: "ready", reason: null, required: 0, signed: 0, waiting_on: [], reviewers: [] },
    sections: Array.from({ length: 18 }, (_, i) => ({ id: `s${i}`, title: `Section ${i}`, markdown: `Text ${i}.` })) };
  const verdicts = reader(atPhase(plan, "asking", 6));
  await screen.findByTestId("plan-approve-build");
  await press("plan-approve-build");
  expect(verdicts).toMatchObject([{ rev: 7, approved: true }]);
});
