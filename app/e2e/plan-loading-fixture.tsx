import { createRoot } from "react-dom/client";
import type { Plan, VisualDTO } from "../src/api/client";
import { PlanReader } from "../src/screens/Session/Visuals/PlanReader";
import type { PlanDocClient, PlansClient, VisualsClient } from "../src/screens/Session/Visuals/client";
import "../src/styles.css";

const visual: VisualDTO = {
  id: "v_narrow", session: "boss", title: "Webhook delivery", by: "supervisor", kind: "plan",
  rev: 1, kept: false, unread: false, created_at: 1,
};
const plan: Plan = {
  ...visual, state: "open", markdown: "", lede: "", queued: 0, split: [],
  sections: [{ id: "context", title: "Context", markdown: "Teams poll today." }],
  decisions: [{
    id: "delivery", section: "context", title: "Where should we keep webhook delivery state while providers are unavailable?",
    options: [{ id: "db", label: "Use a table" }, { id: "queue", label: "Use a queue" }],
  }],
  outbox: [{
    client_id: "queued-comment", tail: "/comments", body: { rev: 1, text: "Check delivery state" }, state: "waiting",
  }],
};
const pending = new Promise<Plan>((resolve) => {
  Object.assign(window, { showPlan: () => resolve(plan) });
});
const read = async () => plan;
const client: PlansClient & PlanDocClient & VisualsClient & { cancelPlan: typeof read } = {
  plan: () => pending, decidePlan: read, cancelPlan: read,
  planHistory: async () => ({ events: [] }),
  planRevisionChanges: async () => ({ revision: plan, previous: null, changes: [] }),
  commentPlan: read, replyPlan: read, resolvePlanThread: read, suggestPlan: read, editPlan: read,
  acceptPlanSuggestion: read, rejectPlanSuggestion: read, confirmPlan: read,
  visuals: async () => [visual], answerVisual: async () => visual, dismissVisual: async () => visual,
  keepVisual: async () => visual, unkeepVisual: async () => visual, markVisualRead: async () => {},
};

createRoot(document.getElementById("root")!).render(
  <div className="flex h-dvh w-full">
    <PlanReader client={client} visual={visual} onBack={() => {}} onChanged={() => {}} />
  </div>,
);
