import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import type { PlanAnchor, VisualDTO } from "../../../api/client";
import type { PlanSectionDTO } from "../../../api/schema";
import { atPhase, versionSteps } from "../../../test/planSteps";
import { DiagramViewer } from "./DiagramViewer";
import { PlanReader } from "./PlanReader";
import { savePlanDraft } from "./planDrafts";
import type { PlanDocClient, PlansClient, VisualsClient } from "./client";

// mermaid draws its nodes as groups marked with their ids (data-id), as the real one does.
vi.mock("mermaid", () => ({
  default: {
    initialize: () => {},
    render: async () => ({ svg: `<svg viewBox="0 0 400 200"><g class="node default" id="flowchart-Auth-0" data-id="Auth"><rect width="80" height="40"/></g>`
      + `<g class="node default" id="flowchart-Api-1" data-id="Api"><rect x="200" width="80" height="40"/></g></svg>` }),
  },
}));

const visual: VisualDTO = { id: "v_plan", session: "boss", title: "Presets", by: "supervisor", kind: "plan", rev: 1, kept: false, unread: false, created_at: 1 };

afterEach(() => {
  cleanup();
  // An unsent comment outlives its reader.
  savePlanDraft({ app: null, doc: JSON.stringify([visual.id, null]) }, "comment", null);
});

it("starts a comment pinned to the mermaid node clicked in the full-window viewer", async () => {
  const plan = atPhase({ id: visual.id, session: "boss", title: "Cloud workers", rev: 1, state: "open", markdown: "…", lede: "", queued: 0, created_at: 1, split: [],
    sections: [{ id: "summary", title: "Summary", markdown: "One page." }, { id: "flow", title: "Flow", kind: "mermaid", markdown: "graph LR; Auth-->Api" }],
    decisions: [], threads: [] }, "asking");
  const sent: PlanAnchor[] = [];
  const now = () => plan;
  const client: VisualsClient & PlansClient & PlanDocClient = {
    visuals: async () => [visual], answerVisual: async () => visual, dismissVisual: async () => visual,
    keepVisual: async () => visual, unkeepVisual: async () => visual, markVisualRead: async () => {},
    plan: async () => plan, decidePlan: async () => plan,
    commentPlan: async (_id, _rev, anchor) => { sent.push(anchor); return now(); },
    replyPlan: async () => now(), resolvePlanThread: async () => now(), suggestPlan: async () => now(),
    acceptPlanSuggestion: async () => now(), rejectPlanSuggestion: async () => now(), editPlan: async () => now(), confirmPlan: async () => now(),
    ...versionSteps(now),
  };
  render(<PlanReader client={client} visual={visual} onBack={() => {}} onChanged={() => {}} />);
  fireEvent.click(await screen.findByTestId("diagram-open"));
  const viewer = screen.getByTestId("diagram-viewer");
  await waitFor(() => expect(viewer.querySelector('[data-id="Auth"]')).toBeTruthy());

  fireEvent.click(viewer.querySelector('[data-id="Auth"] rect')!);
  const draft = within(screen.getByTestId("diagram-viewer-rail")).getByTestId("thread-draft");
  // Written in the viewer's rail only: not a second time beside the doc.
  expect(screen.getAllByTestId("thread-draft")).toEqual([draft]);
  fireEvent.change(within(draft).getByRole("textbox"), { target: { value: "Why not SSO?" } });
  await act(async () => fireEvent.submit(draft));
  expect(sent).toEqual([{ kind: "diagram", section: "flow", node: "Auth" }]);

  // Esc closes the viewer, not the plan.
  fireEvent.keyDown(document.body, { key: "Escape" });
  expect(screen.queryByTestId("diagram-viewer")).toBeNull();
  expect(screen.getByTestId("plan-doc")).toBeTruthy();
});

it("keeps the typed text when a second click in the full-window viewer re-pins the comment", async () => {
  const plan = atPhase({ id: visual.id, session: "boss", title: "Cloud workers", rev: 1, state: "open", markdown: "…", lede: "", queued: 0, created_at: 1, split: [],
    sections: [{ id: "summary", title: "Summary", markdown: "One page." }, { id: "flow", title: "Flow", kind: "mermaid", markdown: "graph LR; Auth-->Api" }],
    decisions: [], threads: [] }, "asking");
  const sent: PlanAnchor[] = [];
  const now = () => plan;
  const client: VisualsClient & PlansClient & PlanDocClient = {
    visuals: async () => [visual], answerVisual: async () => visual, dismissVisual: async () => visual,
    keepVisual: async () => visual, unkeepVisual: async () => visual, markVisualRead: async () => {},
    plan: async () => plan, decidePlan: async () => plan,
    commentPlan: async (_id, _rev, anchor) => { sent.push(anchor); return now(); },
    replyPlan: async () => now(), resolvePlanThread: async () => now(), suggestPlan: async () => now(),
    acceptPlanSuggestion: async () => now(), rejectPlanSuggestion: async () => now(), editPlan: async () => now(), confirmPlan: async () => now(),
    ...versionSteps(now),
  };
  render(<PlanReader client={client} visual={visual} onBack={() => {}} onChanged={() => {}} />);
  fireEvent.click(await screen.findByTestId("diagram-open"));
  const viewer = screen.getByTestId("diagram-viewer");
  await waitFor(() => expect(viewer.querySelector('[data-id="Api"]')).toBeTruthy());

  fireEvent.click(viewer.querySelector('[data-id="Auth"] rect')!);
  const draft = within(screen.getByTestId("diagram-viewer-rail")).getByTestId("thread-draft");
  fireEvent.change(within(draft).getByRole("textbox"), { target: { value: "Why not SSO?" } });

  // A second click on the drawing re-pins the comment; the half-written text stays.
  fireEvent.click(viewer.querySelector('[data-id="Api"] rect')!);
  const repinned = within(screen.getByTestId("diagram-viewer-rail")).getByTestId("thread-draft");
  expect(within(repinned).getByRole("textbox")).toHaveProperty("value", "Why not SSO?");
  await act(async () => fireEvent.submit(repinned));
  expect(sent).toEqual([{ kind: "diagram", section: "flow", node: "Api" }]);
});

it("keeps a point pin on its spot in the drawing at every zoom level", async () => {
  const section: PlanSectionDTO = { id: "arch", title: "Architecture", kind: "svg",
    markdown: `<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 400 200"><rect width="10" height="10"/></svg>` };
  render(<DiagramViewer section={section} figure={1} pins={[{ id: 3, point: { x: 100, y: 150 } }]} onClose={() => {}} />);
  const viewer = screen.getByTestId("diagram-viewer");
  const stage = screen.getByTestId("diagram-viewer-stage");
  const marker = await waitFor(() => viewer.querySelector<HTMLElement>('[data-pin="3"]')!);
  // Where the marker is, in the drawing's own units: its share of the stage, which is drawn at the zoom.
  const spot = () => {
    const zoom = Number(viewer.dataset.zoom);
    const width = parseFloat(stage.style.width);
    const height = width / 2;          // the drawing is 400 × 200
    return { width, x: (parseFloat(marker.style.left) / 100) * width / zoom, y: (parseFloat(marker.style.top) / 100) * height / zoom };
  };
  const before = spot();
  expect(before).toMatchObject({ x: 100, y: 150 });
  fireEvent.click(within(viewer).getByRole("button", { name: "Zoom in" }));
  fireEvent.click(within(viewer).getByRole("button", { name: "Zoom in" }));
  const after = spot();
  expect(after.width).toBeGreaterThan(before.width);
  expect(after.x).toBeCloseTo(100);
  expect(after.y).toBeCloseTo(150);
});
