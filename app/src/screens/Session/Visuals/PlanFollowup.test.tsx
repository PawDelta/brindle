import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, expect, it } from "vitest";
import type { Plan, VisualDTO } from "../../../api/client";
import { createAppStore, initialState, type AppState } from "../../../store/store";
import { StoreContext } from "../../../store/useStore";
import { atPhase, versionSteps } from "../../../test/planSteps";
import type { PlanDocClient, PlansClient, VisualsClient } from "./client";
import { PlanReader } from "./PlanReader";

afterEach(cleanup);

it("lets the owner send back a teammate reply and a later comment once each on the latest redirected revision", async () => {
  const visual: VisualDTO = { id: "v_followup", session: "boss", title: "Presets", by: "supervisor",
    kind: "plan", rev: 2, kept: false, unread: false, created_at: 1 };
  const passage = "Presets belong to each org.";
  const reply = "Include existing presets.";
  let plan: Plan = atPhase({
    ...visual, state: "redirected", verdict: { approved: false, at: 3, rev: 2 },
    markdown: passage, lede: "", queued: 0, split: [], decisions: [],
    sections: [{ id: "summary", title: "Summary", markdown: passage }],
    threads: [{ id: 1, kind: "comment", rev: 2, author: "person", text: "Explain migration.",
      at: 2, status: "open", sent: true, anchor: { kind: "section", section: "summary" },
      replies: [
        { id: 3, author: "teammate:alex", text: reply, at: 4, sent: false },
        { id: 4, author: "teammate:alex", text: "Question failed", at: 5, sent: false, failed_question_id: 9 },
      ] }],
  }, "draft");
  const read = async () => plan;
  const delivered: string[] = [];
  const client: PlansClient & PlanDocClient & VisualsClient = {
    visuals: async () => [visual], answerVisual: async () => visual, dismissVisual: async () => visual,
    keepVisual: async () => visual, unkeepVisual: async () => visual, markVisualRead: async () => {},
    plan: read, replyPlan: read, resolvePlanThread: read, suggestPlan: read, acceptPlanSuggestion: read,
    rejectPlanSuggestion: read, editPlan: read, confirmPlan: read, ...versionSteps(() => plan),
    commentPlan: async (_id, rev, anchor, text, question) => {
      plan = { ...plan, threads: [...plan.threads!, { id: 2, kind: "comment", rev, author: "person",
        anchor: { ...anchor, state: "current" }, text, question, at: 4, status: "open", sent: false }] };
      return plan;
    },
    decidePlan: async (id, verdict) => {
      if (id !== plan.id || verdict.rev !== plan.rev || verdict.approved !== false || !verdict.follow_up)
        throw new Error("Already decided");
      plan = { ...plan, threads: plan.threads!.map(thread => {
        const replies = thread.replies?.map(item => {
          if (item.sent || item.failed_question_id != null) return item;
          delivered.push(item.text);
          return { ...item, sent: true };
        });
        if (thread.sent || thread.question) return { ...thread, replies };
        delivered.push(thread.text);
        return { ...thread, sent: true };
      }) };
      return plan;
    },
  };
  render(<PlanReader client={client} visual={visual} onBack={() => {}} onChanged={() => {}} />);
  const pending = await screen.findByTestId<HTMLButtonElement>("plan-send-back");
  expect(pending.disabled).toBe(false);
  await act(async () => { fireEvent.click(pending); });
  expect(delivered).toEqual([reply]);
  expect(screen.getByTestId<HTMLButtonElement>("plan-send-back").disabled).toBe(true);
  const range = document.createRange();
  range.selectNodeContents(await screen.findByText(passage));
  window.getSelection()!.removeAllRanges();
  window.getSelection()!.addRange(range);
  fireEvent.mouseUp(screen.getByTestId("plan-doc"));
  fireEvent.click(screen.getByRole("toolbar").querySelector<HTMLElement>('[data-action="comment"]')!);
  const draft = screen.getByTestId("thread-draft");
  const feedback = "Keep presets private to each org.";
  fireEvent.change(within(draft).getByRole("textbox"), { target: { value: feedback } });
  expect(screen.getByTestId<HTMLButtonElement>("plan-send-back").disabled).toBe(false);
  await act(async () => { fireEvent.submit(draft); });
  expect(screen.getByTestId("thread-2").textContent).toContain(feedback);
  const enabled = screen.getByTestId<HTMLButtonElement>("plan-send-back");
  expect(enabled.disabled).toBe(false);
  await act(async () => { fireEvent.click(enabled); });
  expect(delivered).toEqual([reply, feedback]);
  const afterSend = screen.getByTestId<HTMLButtonElement>("plan-send-back");
  expect(afterSend.disabled).toBe(true);
});

it("sends back a plan whose session ended as a whole verdict, not a follow-up", async () => {
  const visual: VisualDTO = { id: "v_ended", session: "gone", title: "Presets", by: "supervisor",
    kind: "plan", rev: 1, kept: false, unread: false, created_at: 1 };
  let plan: Plan = atPhase({ ...visual, state: "closed", verdict: null, markdown: "Presets.", lede: "", queued: 0,
    split: [], decisions: [], sections: [{ id: "summary", title: "Summary", markdown: "Presets." }], threads: [] }, "draft");
  const read = async () => plan;
  const verdicts: unknown[] = [];
  const client: PlansClient & PlanDocClient & VisualsClient = {
    visuals: async () => [visual], answerVisual: async () => visual, dismissVisual: async () => visual,
    keepVisual: async () => visual, unkeepVisual: async () => visual, markVisualRead: async () => {},
    plan: read, commentPlan: read, replyPlan: read, resolvePlanThread: read, suggestPlan: read,
    acceptPlanSuggestion: read, rejectPlanSuggestion: read, editPlan: read, confirmPlan: read, ...versionSteps(() => plan),
    decidePlan: async (_id, verdict) => { verdicts.push(verdict); return (plan = { ...plan, state: "redirected" }); },
  };
  render(<PlanReader client={client} visual={visual} onBack={() => {}} onChanged={() => {}} />);
  const button = await screen.findByTestId("plan-send-back");
  await act(async () => { fireEvent.click(button); });
  expect(verdicts).toEqual([expect.objectContaining({ rev: 1, approved: false })]);
  expect(verdicts[0]).not.toHaveProperty("follow_up");
  expect(screen.getByTestId("plan-decided").dataset.state).toBe("redirected");
});

it("offers Send back again with nothing new once the session it was sent to has stopped", async () => {
  const visual: VisualDTO = { id: "v_stopped", session: "boss", title: "Presets", by: "supervisor",
    kind: "plan", rev: 1, kept: false, unread: false, created_at: 1 };
  const plan: Plan = atPhase({ ...visual, state: "redirected", verdict: { approved: false, at: 2, rev: 1 }, markdown: "Presets.",
    lede: "", queued: 0, split: [], decisions: [], sections: [{ id: "summary", title: "Summary", markdown: "Presets." }], threads: [] }, "draft");
  const read = async () => plan;
  const client: PlansClient & PlanDocClient & VisualsClient = {
    visuals: async () => [visual], answerVisual: async () => visual, dismissVisual: async () => visual,
    keepVisual: async () => visual, unkeepVisual: async () => visual, markVisualRead: async () => {},
    plan: read, commentPlan: read, replyPlan: read, resolvePlanThread: read, suggestPlan: read, decidePlan: read,
    acceptPlanSuggestion: read, rejectPlanSuggestion: read, editPlan: read, confirmPlan: read, ...versionSteps(() => plan),
  };
  const withRoot = (status: string) => ({ ...initialState, workspaces: [{ id: "ws", agents: [{ id: "boss", status }] }] }) as unknown as AppState;
  const reader = (status: string) => <StoreContext.Provider value={createAppStore(withRoot(status))}>
    <PlanReader client={client} visual={visual} onBack={() => {}} onChanged={() => {}} />
  </StoreContext.Provider>;
  const shown = render(reader("idle"));
  expect((await screen.findByTestId<HTMLButtonElement>("plan-send-back")).disabled).toBe(true);
  shown.rerender(reader("failed"));
  await waitFor(() => expect(screen.getByTestId<HTMLButtonElement>("plan-send-back").disabled).toBe(false));
});
