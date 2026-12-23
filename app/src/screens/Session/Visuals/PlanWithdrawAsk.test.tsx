import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, expect, it } from "vitest";
import type { Plan, VisualDTO } from "../../../api/client";
import { atPhase, versionReply } from "../../../test/planSteps";
import { PlanReader } from "./PlanReader";

afterEach(cleanup);

it("withdraws the asking version and returns the reader to its draft", async () => {
  const visual: VisualDTO = { id: "v_plan", session: "boss", title: "Presets", by: "supervisor",
    kind: "plan", rev: 4, kept: false, unread: false, created_at: 1 };
  const base: Plan = { id: visual.id, session: visual.session, title: visual.title, rev: visual.rev, state: "open",
    markdown: "Presets per org.", lede: "", queued: 0, created_at: 1, split: [], decisions: [], threads: [],
    sections: [{ id: "summary", title: "Summary", markdown: "Presets per org." }] };
  let plan = atPhase(base, "asking", 2);
  const withdrawn: [string, number][] = [];
  const client = {
    plan: async () => plan,
    decidePlan: async () => plan,
    commentPlan: async () => plan, replyPlan: async () => plan, resolvePlanThread: async () => plan,
    suggestPlan: async () => plan, acceptPlanSuggestion: async () => plan, rejectPlanSuggestion: async () => plan,
    editPlan: async () => plan, confirmPlan: async () => plan,
    withdrawPlanAsk: async (id: string, version: number) => {
      withdrawn.push([id, version]);
      plan = atPhase(base, "draft");
      return versionReply(plan);
    },
  };

  render(<PlanReader client={client} visual={visual} onBack={() => {}} onChanged={() => {}} />);
  const button = await screen.findByTestId("plan-withdraw-ask");
  await act(async () => fireEvent.click(button));

  expect(withdrawn).toEqual([[base.id, 2]]);
  expect(screen.getByTestId("plan-version").dataset.state).toBe("draft");
  expect(screen.queryByTestId("plan-withdraw-ask")).toBeNull();
});
