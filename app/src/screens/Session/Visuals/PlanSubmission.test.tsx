import { act, cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, expect, it } from "vitest";
import type { VisualDTO } from "../../../api/client";
import { atPhase, versionSteps } from "../../../test/planSteps";
import type { PlanDocClient, PlansClient, VisualsClient } from "./client";
import { PlanReader } from "./PlanReader";

afterEach(cleanup);

it("delivers each comment once when Send back loses the response and the reader reopens", async () => {
  const visual: VisualDTO = { id: "v_submission", session: "boss", title: "Workers", by: "supervisor", kind: "plan",
    rev: 1, kept: false, unread: false, created_at: 1 };
  const passage = "Workers run locally.";
  let plan = atPhase({ id: visual.id, session: "boss", title: visual.title, rev: 1, state: "open", markdown: "…",
    lede: "", queued: 0, created_at: 1, split: [], sections: [{ id: "summary", title: "Summary", markdown: passage }],
    decisions: [], threads: [] }, "asking");
  const read = async () => plan;
  const committed = new Set<string>();
  const deliveries: string[][] = [];
  let lost = 2;
  const client: PlansClient & PlanDocClient & VisualsClient = {
    visuals: async () => [visual], answerVisual: async () => visual, dismissVisual: async () => visual,
    keepVisual: async () => visual, unkeepVisual: async () => visual, markVisualRead: async () => {},
    plan: read, replyPlan: read, resolvePlanThread: read, suggestPlan: read, acceptPlanSuggestion: read,
    rejectPlanSuggestion: read, editPlan: read, confirmPlan: read, ...versionSteps(() => plan),
    commentPlan: async (_id, rev, anchor, text, _question, submissionId) => {
      if (!submissionId || !committed.has(submissionId)) {
        if (submissionId) committed.add(submissionId);
        const threads = plan.threads ?? [];
        plan = { ...plan, threads: [...threads, { id: threads.length + 1, kind: "comment", rev, anchor: { ...anchor, state: "current" },
          author: "person", text, status: "open", at: 1 }] };
      }
      if (lost-- > 0) throw new Error("Connection closed");
      return plan;
    },
    decidePlan: async () => {
      deliveries.push((plan.threads ?? []).map(t => t.text));
      return { ...plan, state: "redirected" };
    },
  };
  const open = () => render(<PlanReader client={client} visual={visual} onBack={() => {}} onChanged={() => {}} />);
  const view = open();
  const range = document.createRange();
  range.selectNodeContents(await screen.findByText(passage));
  window.getSelection()!.removeAllRanges();
  window.getSelection()!.addRange(range);
  fireEvent.mouseUp(screen.getByTestId("plan-doc"));
  fireEvent.click(screen.getByRole("toolbar").querySelector<HTMLElement>('[data-action="comment"]')!);
  const sendBack = () => act(async () => { fireEvent.click(screen.getByTestId("plan-send-back")); });
  for (const value of ["Which workers?", "Where exactly?"]) {
    fireEvent.change(within(screen.getByTestId("thread-draft")).getByRole("textbox"), { target: { value } });
    await sendBack();
  }
  expect(deliveries).toEqual([]);
  view.unmount();
  // Another section changes before the reader reopens. The selected passage is unchanged.
  plan = { ...plan, rev: 2, sections: [...plan.sections, { id: "extra", title: "Extra", markdown: "More context." }] };
  open();
  await screen.findByTestId("thread-draft");
  fireEvent.change(within(screen.getByTestId("thread-draft")).getByRole("textbox"),
    { target: { value: "Which workers?" } });
  await sendBack();
  expect(deliveries).toEqual([["Which workers?", "Where exactly?"]]);
  expect(screen.queryByTestId("thread-draft")).toBeNull();
});
