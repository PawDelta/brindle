import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import type { PlanAnchor, VisualDTO } from "../../../api/client";
import type { PlanSectionDTO } from "../../../api/schema";
import { atPhase, versionSteps } from "../../../test/planSteps";
import { DiagramViewer } from "./DiagramViewer";
import { Diagram } from "./DocDiagram";
import { PlanReader } from "./PlanReader";
import { savePlanDraft } from "./planDrafts";
import type { PlanDocClient, PlansClient, VisualsClient } from "./client";

// mermaid draws its nodes as groups marked with their ids (data-id), as the real one does.
vi.mock("mermaid", () => ({
  default: {
    initialize: () => {},
    render: async (_id: string, source: string) => ({ svg: source.startsWith("mindmap")
      ? '<svg viewBox="0 0 400 200"><g class="node mindmap-node" data-id="1"><rect/></g></svg>'
      : source.startsWith("classDiagram")
      ? '<svg viewBox="0 0 400 200"><g class="node" data-id="note0"><g class="label noteLabel"/></g></svg>'
      : `<svg viewBox="0 0 400 200"><g class="node default" id="flowchart-Auth-0" data-id="Auth"><rect width="80" height="40"/></g>`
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

it.each(["viewer", "plain reader"])("keeps the typed text when a second drawing comment starts in the %s", async (surface) => {
  const plan = atPhase({ id: visual.id, session: "boss", title: "Cloud workers", rev: 1, state: "open", markdown: "…", lede: "", queued: 0, created_at: 1, split: [],
    sections: [{ id: "summary", title: "Summary", markdown: "One page." }, { id: "flow", title: "Flow", kind: "mermaid", markdown: "graph LR; Auth-->Api" },
      { id: "detail", title: "Detail", kind: "mermaid", markdown: "graph LR; Auth-->Api" }],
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
  fireEvent.click((await screen.findAllByTestId("diagram-open"))[0]);
  const viewer = screen.getByTestId("diagram-viewer");
  await waitFor(() => expect(viewer.querySelector('[data-id="Api"]')).toBeTruthy());

  fireEvent.click(viewer.querySelector('[data-id="Auth"] rect')!);
  const draft = within(screen.getByTestId("diagram-viewer-rail")).getByTestId("thread-draft");
  fireEvent.change(within(draft).getByRole("textbox"), { target: { value: "Why not SSO?" } });

  if (surface === "plain reader") {
    fireEvent.keyDown(document.body, { key: "Escape" });
    fireEvent.click(within(screen.getByRole("region", { name: "Detail" })).getByRole("button", { name: "Comment" }));
    const repinned = screen.getByTestId("thread-draft");
    expect(within(repinned).getByRole("textbox")).toHaveProperty("value", "Why not SSO?");
    await act(async () => fireEvent.submit(repinned));
    expect(sent).toEqual([{ kind: "diagram", section: "detail" }]);
    return;
  }

  // A second click on the drawing re-pins the comment; the half-written text stays.
  fireEvent.click(viewer.querySelector('[data-id="Api"] rect')!);
  const repinned = within(screen.getByTestId("diagram-viewer-rail")).getByTestId("thread-draft");
  expect(within(repinned).getByRole("textbox")).toHaveProperty("value", "Why not SSO?");
  await act(async () => fireEvent.submit(repinned));
  expect(sent).toEqual([{ kind: "diagram", section: "flow", node: "Api" }]);
});

it("uses the inline drawing's responsive width for a small SVG in the viewer", () => {
  const section: PlanSectionDTO = { id: "arch", title: "Architecture", kind: "svg",
    markdown: '<svg viewBox="0 0 10 10"><rect width="10" height="10"/></svg>' };
  render(<><Diagram section={section} figure={1} source={{ title: "Plan", rev: 1 }} /><DiagramViewer section={section} figure={1} pins={[]} onClose={() => {}} /></>);
  const inline = document.querySelector<HTMLElement>("[data-diagram-scroll] > div")!;
  expect(screen.getByTestId("diagram-viewer-stage").style.width).toBe(inline.style.width);
});

it("keeps a point pin on its spot in the drawing at every zoom level", async () => {
  const section: PlanSectionDTO = { id: "arch", title: "Architecture", kind: "svg",
    markdown: `<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 800 400"><rect width="10" height="10"/></svg>` };
  render(<DiagramViewer section={section} figure={1} pins={[{ id: 3, point: { x: 100, y: 150 } }]} onClose={() => {}} />);
  const viewer = screen.getByTestId("diagram-viewer");
  const stage = screen.getByTestId("diagram-viewer-stage");
  const marker = await waitFor(() => viewer.querySelector<HTMLElement>('[data-pin="3"]')!);
  // Where the marker is, in the drawing's own units: its share of the stage, which is drawn at the zoom.
  const spot = () => {
    const zoom = Number(viewer.dataset.zoom);
    const width = parseFloat(stage.style.width);
    const height = width / 2;          // the drawing is 800 × 400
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

it.each([
  ["mindmap\n  Root\n    Child\n    Sibling", "1"],
  ['classDiagram\n  class Animal\n  note "First"\n  note "Second"', "note0"],
])("pins a point when a Mermaid item with a reusable ordinal ID is clicked before the drawing is measured", async (markdown, id) => {
  const section: PlanSectionDTO = { id: "arch", title: "Architecture", kind: "mermaid", markdown };
  const anchors: PlanAnchor[] = [];
  // The SVG can receive clicks as soon as Mermaid inserts it, before the observer updates the viewer.
  const observe = vi.spyOn(MutationObserver.prototype, "observe").mockImplementation(() => {});
  try {
    render(<DiagramViewer section={section} figure={1} pins={[]} onComment={(anchor) => anchors.push(anchor)} onClose={() => {}} />);
  } finally {
    observe.mockRestore();
  }
  const viewer = screen.getByTestId("diagram-viewer");
  const item = await waitFor(() => {
    const node = viewer.querySelector(`[data-id="${id}"]`);
    expect(node).toBeTruthy();
    return node!;
  });
  vi.spyOn(item.closest("svg")!, "getBoundingClientRect").mockReturnValue(new DOMRect(0, 0, 400, 200));
  // The click is ignored until the drawing's size has been measured, which follows its mounting.
  await waitFor(() => {
    fireEvent.click(item, { clientX: 100, clientY: 150 });
    expect(anchors).toHaveLength(1);
  });
  expect(anchors).toEqual([{ kind: "diagram", section: "arch", point: { x: 100, y: 150 } }]);
});
