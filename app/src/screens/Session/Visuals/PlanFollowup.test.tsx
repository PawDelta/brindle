import { act, cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, expect, it } from "vitest";
import type { Plan, VisualDTO } from "../../../api/client";
import { atPhase, versionSteps } from "../../../test/planSteps";
import type { PlanDocClient, PlansClient, VisualsClient } from "./client";
import { PlanReader } from "./PlanReader";

afterEach(cleanup);

// Remove .fails when the redirected reader offers Send back again.
it.fails("lets the owner send back a newly posted comment on the latest redirected revision once", async () => {
  const visual: VisualDTO = { id: "v_followup", session: "boss", title: "Presets", by: "supervisor",
    kind: "plan", rev: 2, kept: false, unread: false, created_at: 1 };
  const passage = "Presets belong to each org.";
  let plan: Plan = atPhase({
    ...visual, state: "redirected", verdict: { approved: false, at: 3, rev: 2 },
    markdown: passage, lede: "", queued: 0, split: [], decisions: [],
    sections: [{ id: "summary", title: "Summary", markdown: passage }],
    threads: [{ id: 1, kind: "comment", rev: 2, author: "person", text: "Explain migration.",
      at: 2, status: "open", sent: true, anchor: { kind: "section", section: "summary" } }],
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
        if (thread.sent || thread.question) return thread;
        delivered.push(thread.text);
        return { ...thread, sent: true };
      }) };
      return plan;
    },
  };
  render(<PlanReader client={client} visual={visual} onBack={() => {}} onChanged={() => {}} />);
  const range = document.createRange();
  range.selectNodeContents(await screen.findByText(passage));
  const button = { name: /send back again/i };
  const initiallyDisabled = screen.queryByRole<HTMLButtonElement>("button", button)?.disabled;
  window.getSelection()!.removeAllRanges();
  window.getSelection()!.addRange(range);
  fireEvent.mouseUp(screen.getByTestId("plan-doc"));
  fireEvent.click(screen.getByRole("toolbar").querySelector<HTMLElement>('[data-action="comment"]')!);
  const draft = screen.getByTestId("thread-draft");
  const feedback = "Keep presets private to each org.";
  fireEvent.change(within(draft).getByRole("textbox"), { target: { value: feedback } });
  await act(async () => { fireEvent.submit(draft); });
  expect(screen.getByTestId("thread-2").textContent).toContain(feedback);
  const enabled = screen.getByRole<HTMLButtonElement>("button", button);
  expect(enabled.disabled).toBe(false);
  await act(async () => { fireEvent.click(enabled); });
  expect(delivered).toEqual([feedback]);
  const afterSend = screen.getByRole<HTMLButtonElement>("button", button);
  expect(afterSend.disabled).toBe(true);
  expect(initiallyDisabled).toBe(true);
});
