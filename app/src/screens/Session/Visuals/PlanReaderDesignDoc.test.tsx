import { act, cleanup, fireEvent, render as renderDOM, screen, waitFor, within } from "@testing-library/react";
import { EditorView } from "@codemirror/view";
import type { ReactElement } from "react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { DaemonError, type DocRevisionComparison, type Plan, type SharedDesign, type VisualDTO } from "../../../api/client";
import { createAppStore } from "../../../store/store";
import { inTestStore } from "../../../test/harness";
import { COMMENTS_HIDDEN_KEY } from "./DocBar";
import { Annotated, MarginNote } from "./PlanDesignDoc";
import { PlanReader } from "./PlanReader";
import { SharedDesignReader } from "./SharedDesignReader";
import type { PlanDocClient, PlansClient, SharedDesignClient, VisualsClient } from "./client";
import { atPhase, versionReply, versionSteps } from "../../../test/planSteps";

// Drafts survive unmounts within an app window. Give each test its own window's store.
let store: ReturnType<typeof createAppStore>;
beforeEach(() => { store = createAppStore(); });
afterEach(cleanup);
const render = (ui: ReactElement) => renderDOM(inTestStore(ui, store));

async function openContextSuggestion() {
  await act(async () => {
    fireEvent.click(within(screen.getByRole("toolbar", { name: "For the highlighted text" })).getByRole("button", { name: "Suggest edit" }));
    await import("./DocEditor");
  });
  const box = screen.getByLabelText("Suggestion to Context");
  return EditorView.findFromDOM(box.closest<HTMLElement>(".cm-editor")!)!;
}

/* mermaid draws in the browser; here it returns a fixed drawing. On a source it can't parse it works as
   mermaid does: its temporary container is left in the page body, and an error drawing is added to it
   unless error rendering is suppressed. */
vi.mock("mermaid", () => {
  let suppressed = false;
  return {
    default: {
      initialize: (config: { suppressErrorRendering?: boolean }) => { suppressed = !!config.suppressErrorRendering; },
      render: async (id: string, source: string) => {
        if (!source.includes("broken")) return { svg: `<svg data-mermaid="1"><g></g></svg>` };
        const temp = document.createElement("div");
        temp.id = `d${id}`;
        temp.innerHTML = suppressed ? "" : `<svg data-error="1"></svg>`;
        document.body.append(temp);
        throw new Error("Parse error");
      },
    },
  };
});

const visual: VisualDTO = { id: "v_plan", session: "boss", title: "Webhooks", by: "supervisor", kind: "plan", rev: 1, kept: false, unread: false, created_at: 1 };
const visuals: VisualsClient = {
  visuals: async () => [visual], answerVisual: async () => visual, dismissVisual: async () => visual,
  keepVisual: async () => visual, unkeepVisual: async () => visual, markVisualRead: async () => {},
};
const options = [{ id: "a", label: "A table", pros: ["No new service"], cons: ["Tops out early"] }, { id: "b", label: "A queue", pros: ["Fans out"], cons: ["One more service"] }];
/* A plan on the design-doc spine: Architecture sits inside Proposed design, and the third
   decision names no section, so it goes to Open questions. The engine sends no split; one is
   here anyway, to show the reader never draws it. */
const spine = (more: Partial<Plan> = {}): Plan => (more.phase ? (p: Plan) => p : (p: Plan) => atPhase(p, "asking"))({
  id: visual.id, session: "boss", title: "Webhook delivery", rev: 1, state: "open", markdown: "…", lede: "Deliver signed events.", queued: 0, created_at: 1,
  sections: [
    { id: "context", title: "Context", markdown: "Teams poll today.\n\n- Polling misses short states." },
    { id: "goals", title: "Goals and non-goals", markdown: "**Goals**\n\n- No event is lost.\n\n**Non-goals**\n\n- Exactly-once delivery." },
    { id: "proposed-design", title: "Proposed design", markdown: "An outbox row per event." },
    { id: "architecture", title: "Architecture", markdown: "The dispatcher signs each payload." },
    { id: "alternatives", title: "Alternatives considered", markdown: "- **Keep polling.** Every team still runs a cron job.\n- **A relay.** Payloads leave the machine." },
    { id: "risks", title: "Risks and what's hard to undo", markdown: "**Hard to undo:** the payload shape.\n\n- Dead endpoints flood the Inbox." },
    { id: "rollout", title: "Rollout and tasks", markdown: "1. **Lands dark.** Events are written, never sent.\n2. **Reaches teams.** The dispatcher ships.\n\n### What gets built\n\n- The outbox" },
    { id: "open-questions", title: "Open questions", markdown: "None." },
  ],
  decisions: [
    { id: "store", title: "Where should delivery state live?", section: "proposed-design", mine: "a", challenge: "Write locks could stall delivery.", options },
    { id: "loud", title: "How should failures show up?", section: "architecture", mine: "a", options },
    { id: "reach", title: "How should it reach teams?", options },
  ],
  needs_approvers: true,   // others approve it too: Approve stays its own press (PlanSolo.test.tsx)
  split: [{ id: "outbox", title: "Outbox", files: ["src/outbox.py"], test: "pytest outbox", state: "queued", test_state: "not run" }],
  threads: [
    { id: 1, kind: "comment", rev: 1, author: "person", text: "Retry-After?", status: "open", at: 1, anchor: { kind: "text", section: "proposed-design", start: 3, end: 9, quote: "outbox", state: "current" } },
    { id: 2, kind: "comment", rev: 1, author: "person", text: "Which relay?", status: "open", at: 1, anchor: { kind: "text", section: "alternatives", start: 88, end: 95, quote: "machine", state: "current" } },
    { id: 3, kind: "suggestion", rev: 1, author: "person", text: "", status: "open", at: 1, before: "Dead", after: "Failing", anchor: { kind: "text", section: "risks", start: 40, end: 44, quote: "Dead", state: "current" } },
    { id: 4, kind: "suggestion", rev: 1, author: "person", text: "", status: "open", at: 1, before: "Teams", after: "Admins", anchor: { kind: "text", section: "context", start: 0, end: 5, quote: "Teams", state: "current" } },
  ],
  ...more,
});
const writes = (plan: Plan) => ({
  commentPlan: async () => plan, replyPlan: async () => plan, resolvePlanThread: async () => plan, suggestPlan: async () => plan,
  acceptPlanSuggestion: async () => plan, rejectPlanSuggestion: async () => plan, editPlan: async () => plan, confirmPlan: async () => plan,
  ...versionSteps(() => plan),
}) satisfies PlanDocClient;

it.each([
  { reader: "author", state: "open" },
  { reader: "teammate", state: "open" },
  { reader: "author", state: "closed" },
] as const)("$reader keeps the folded spine toolbar, page and action rows while a $state plan loads", async ({ reader, state }) => {
  const { design, client: shared } = teammateDoc(async () => {});
  const plan: SharedDesign = {
    ...design,
    state,
    verdict: state === "closed" ? {
      approved: false, at: 2, rev: design.rev,
      note: "The delivery requirements changed, so record the outstanding work before reopening the design.",
      comments: [{ section: "context", text: "Confirm what happens to existing events during the migration." }],
    } : undefined,
    decisions: design.decisions.map((decision) => ({
      ...decision, title: `Where should we keep ${decision.title} when a provider is unavailable and delivery resumes later?`,
    })),
    outbox: [{ client_id: "queued-comment", tail: "/comments", body: { rev: design.rev, text: "Check delivery state" }, state: "waiting" }],
  };
  let resolve!: (plan: SharedDesign) => void;
  const pending = new Promise<SharedDesign>((done) => { resolve = done; });
  const history = async () => ({ events: [] });
  const changes = async () => ({ revision: plan, previous: null, changes: [] });
  const client = { ...visuals, ...writes(plan), plan: () => pending, decidePlan: async () => plan, planHistory: history, planRevisionChanges: changes };
  const sharedClient = { ...shared, sharedDesign: () => pending, sharedDesignHistory: history, sharedDesignRevisionChanges: changes };
  const width = vi.spyOn(Element.prototype, "clientWidth", "get").mockReturnValue(390);
  try {
    const { container } = render(reader === "author"
      ? <PlanReader client={client} visual={visual} onBack={() => {}} onChanged={() => {}} />
      : <SharedDesignReader client={sharedClient} docId={plan.id} title={plan.title} onBack={() => {}} />);
    const slots = (element: Element) => [...element.children].map((child) => [child.tagName, child.className]);
    const structure = () => {
      const layout = container.querySelector<HTMLElement>('[data-layout="planning-doc"][data-folded="true"]')!;
      const header = container.querySelector("header")!;
      const toolbar = screen.getByTestId("plan-toolbar-trailing");
      const footer = layout.querySelector("footer")!;
      const page = layout.querySelector("article")!;
      expect(layout.children).toHaveLength(2); // Scrolling page, then the bar.
      expect(toolbar.children).toHaveLength(3); // Presence and queue, review controls, then actions.
      expect(footer.firstElementChild?.children).toHaveLength(2); // Status before actions.
      return {
        frame: slots(layout),
        header: [header.className, slots(header), slots(header.firstElementChild!), slots(toolbar)],
        page: [page.className, page.parentElement?.className],
        footer: [footer.className, slots(footer), slots(footer.firstElementChild!)],
      };
    };
    const loading = structure();
    expect(screen.queryByTestId("plan-decision")).toBeNull();

    await act(async () => resolve(plan));

    expect(screen.getAllByTestId("plan-decision").length).toBeGreaterThan(0);
    expect(screen.getByTestId("plan-rev").getAttribute("aria-pressed")).toBe("false");
    expect(within(screen.getByTestId("plan-doc")).getByTestId("rail-queue")).toBeTruthy();
    expect(structure()).toEqual(loading);
    const footer = within(screen.getByTestId("plan-verdict"));
    if (state === "closed") {
      expect(footer.getByTestId("plan-decided").dataset.state).toBe("closed");
      const notes = within(screen.getByTestId("plan-doc")).getByRole("region", { name: "Verdict notes" });
      expect(notes.querySelectorAll("p")).toHaveLength(2);
    } else {
      expect(footer.getByTestId("plan-next-decision")).toBeTruthy();
    }
  } finally {
    width.mockRestore();
  }
});

it("reads a spine plan as the planning doc: numbered sections, each decision in its section, and Approve waits for every pick", async () => {
  const plan = spine({ threads: spine().threads!.map((t) => ({ ...t, sent: true })) });
  const verdicts: unknown[] = [];
  const client: PlansClient & PlanDocClient & VisualsClient = { ...visuals, ...writes(plan), plan: async () => plan, decidePlan: async (_id, verdict) => { verdicts.push(verdict); return plan; },
    approvePlanVersion: async (_id, version) => { verdicts.push({ approve: version }); return versionReply(plan); },
    confirmPlan: async (_id, _rev, decision, option) => { verdicts.push({ [decision]: option }); return plan; } };
  render(<PlanReader client={client} visual={visual} onBack={() => {}} onChanged={() => {}} />);
  await screen.findByTestId("plan-left");
  const doc = screen.getByTestId("plan-doc");

  // Numbered spine sections only (Architecture is inside Proposed design).
  expect([...doc.querySelectorAll<HTMLElement>("[data-spine]")].map((s) => s.dataset.spine)).toEqual(["context", "goals", "proposed-design", "alternatives", "risks", "rollout", "open-questions"]);

  // Inline at its anchored section, a sub-section's inside that sub-section, an unanchored one in Open questions.
  const inRegion = (name: string) => within(doc).getByRole("region", { name }).querySelectorAll<HTMLElement>("[data-testid=plan-decision]");
  expect([...inRegion("Proposed design")].map((d) => d.dataset.decision)).toEqual(["store", "loud"]);
  expect([...inRegion("Architecture")].map((d) => d.dataset.decision)).toEqual(["loud"]);
  expect([...inRegion("Open questions")].map((d) => d.dataset.decision)).toEqual(["reach"]);

  // Recommendations start picked; Approve counts the decisions without one, and approves nothing yet.
  const approve = () => screen.getByTestId("plan-approve") as HTMLButtonElement;
  const card = (id: string) => doc.querySelector<HTMLElement>(`[data-testid=plan-decision][data-decision=${id}]`)!;
  expect(approve().dataset.state).toBe("pick");
  await act(async () => fireEvent.click(approve()));
  expect(verdicts).toEqual([]);
  expect(screen.queryByTestId("footer-feedback")).toBeNull();
  expect(screen.getByTestId("plan-next").dataset.left).toBe("1");
  await act(async () => fireEvent.click(within(card("store")).getAllByRole("radio")[1]));
  expect(card("store").dataset.state).toBe("decided");
  expect(card("loud").dataset.state).toBe("decided");
  expect(screen.getByTestId("footer-feedback").dataset.count).toBe("1"); // A pick off the recommendation.
  // Each pick is saved as it is made: Approve waits for the last save to come back.
  await act(async () => fireEvent.click(within(card("reach")).getAllByRole("radio")[0]));
  expect(screen.getByTestId("plan-next").dataset.state).toBe("ready");
  expect(screen.getByTestId("footer-feedback").dataset.count).toBe("2"); // A pick with no recommendation also counts.
  expect(approve().dataset.state).toBe("ready");
  await act(async () => fireEvent.click(approve()));
  // Each pick reached the engine before the version was approved, the recommendation left as it was too.
  expect(verdicts).toEqual([{ store: "b" }, { reach: "a" }, { loud: "a" }, { approve: 1 }]);
  expect(screen.queryByTestId("task-outbox")).toBeNull();
});

it("an Approve the engine refuses for a reason other than a newer revision shows that reason", async () => {
  const plan = spine({ decisions: [], threads: [],
    gate: { state: "ready", required: 0, signed: 0, waiting_on: [],
      reviewers: [{ sub: "sam", required: false, status: "waiting" }] } });
  const why = "Risks and what's hard to undo is required by the Design review template: fill it in before this is signed off";
  const client: PlansClient & PlanDocClient & VisualsClient = { ...visuals, ...writes(plan), plan: async () => plan, decidePlan: async () => plan,
    approvePlanVersion: async () => { throw new DaemonError("required_sections_missing", why, 409); } };
  render(<PlanReader client={client} visual={visual} onBack={() => {}} onChanged={() => {}} />);
  const approve = (await screen.findByTestId("plan-approve")) as HTMLButtonElement;
  expect(screen.getByTestId("plan-left").querySelector("[data-waiting]")).toBeNull();
  expect(approve.disabled).toBe(false);
  await act(async () => fireEvent.click(approve));
  expect(within(screen.getByTestId("plan-verdict")).getByRole("alert").textContent).toContain("Risks and what's hard to undo");
});

/* The engine as it keeps picks: each voter's one pick per decision, in `library` by account as a
   shared plan's reach the Library (the author is u_author). `hold` keeps the next confirm's
   answer back until `release`. */
function pickEngine(more: Partial<Plan> = {}, library: Record<string, Record<string, string[]>> = {}) {
  let plan = spine({ threads: [], ...more });
  const confirms: unknown[] = [];
  const verdicts: unknown[] = [];
  let held: (() => void) | null = null;
  const state = { hold: false, release: () => held?.() };
  const client: PlansClient & PlanDocClient & VisualsClient = {
    ...visuals, ...writes(plan), plan: async () => plan, decidePlan: async (_id, verdict) => { verdicts.push(verdict); return plan; },
    approvePlanVersion: async (_id, version) => { verdicts.push({ approve: version, picks: Object.fromEntries(plan.decisions.map((d) => [d.id, d.confirmed])) }); return versionReply(plan); },
    confirmPlan: async (_id, rev, decision, option) => {
      confirms.push([rev, decision, option]);
      const cast = Object.fromEntries(Object.entries(library[decision] ?? {}).map(([o, who]) => [o, who.filter((w) => w !== "u_author")]));
      library[decision] = { ...cast, [option]: [...(cast[option] ?? []), "u_author"] };
      plan = { ...plan, decisions: plan.decisions.map((d) => {
        if (d.id !== decision) return d;
        const votes = Object.fromEntries(Object.entries(d.votes ?? {}).map(([o, who]) => [o, who.filter((w) => w !== "person")]));
        return { ...d, confirmed: option, votes: { ...votes, [option]: [...(votes[option] ?? []), "person"] } };
      }) };
      if (state.hold) await new Promise<void>((resolve) => { held = resolve; });
      return plan;
    },
  };
  return { client, confirms, verdicts, state };
}

const radios = (card: HTMLElement) => within(card).getAllByRole("radio") as HTMLInputElement[];

async function openPlan(client: PlansClient & PlanDocClient & VisualsClient) {
  render(<PlanReader client={client} visual={visual} onBack={() => {}} onChanged={() => {}} />);
  await screen.findByTestId("plan-left");
  const doc = screen.getByTestId("plan-doc");
  return (id: string) => doc.querySelector<HTMLElement>(`[data-testid=plan-decision][data-decision=${id}]`)!;
}

it("saves each pick as it is made, a change back included: reopened, the doc keeps it, counts it decided, says who picked what, and Approve sends it", async () => {
  const known = "64680428-2b70-4a42-839b-1b1e05b51ca4";
  const unknown = "81790428-2b70-4a42-839b-1b1e05b51ca4";
  const { client, confirms, verdicts } = pickEngine({ teammate_names: { [known]: "Dana Okafor" }, decisions: spine().decisions.map((d) => (d.id === "store" ? { ...d, votes: { a: [`teammate:${known}`, `teammate:${unknown}`] } } : d)) });
  let card = await openPlan(client);
  expect(within(card("store")).getByTitle("Dana Okafor").textContent).toBe("DO");
  expect(within(card("store")).getByTitle("A teammate").textContent).toBe("AT");
  expect(card("store").innerHTML).not.toContain(known);
  expect(card("store").innerHTML).not.toContain(unknown);
  for (const option of [1, 0]) await act(async () => fireEvent.click(radios(card("store"))[option]));
  expect(confirms).toEqual([[1, "store", "b"], [1, "store", "a"]]);

  // Closed before Approve and opened again: the last pick is still made, and counts.
  cleanup();
  card = await openPlan(client);
  expect(card("store").dataset.state).toBe("decided");
  expect(radios(card("store")).map((r) => r.checked)).toEqual([true, false]);
  expect(screen.getByTestId("plan-next").dataset.left).toBe("1");
  expect(within(card("store")).getByTestId("plan-picks").textContent).toBe("You: A table · Dana Okafor: A table · A teammate: A table");

  await act(async () => fireEvent.click(radios(card("reach"))[1]));
  const approve = screen.getByTestId("plan-approve") as HTMLButtonElement;
  expect(approve.dataset.state).toBe("ready");
  // Approve approves the version with the picks the engine keeps.
  await act(async () => fireEvent.click(approve));
  expect(verdicts).toEqual([{ approve: 1, picks: { store: "a", loud: "a", reach: "b" } }]);
});

it("takes no second pick while one is being saved, so closing before the answer loses none it took", async () => {
  const { client, confirms, state } = pickEngine();
  state.hold = true;
  let card = await openPlan(client);
  await act(async () => fireEvent.click(radios(card("store"))[1]));
  // The first save is still out: the cards take no pick meanwhile.
  expect(radios(card("loud")).map((r) => r.disabled)).toEqual([true, true]);
  await act(async () => fireEvent.click(radios(card("loud"))[1]));
  expect(confirms).toEqual([[1, "store", "b"]]);

  // Closed before its answer; it comes back afterwards, and reopened the pick is there.
  cleanup();
  state.hold = false;
  await act(async () => state.release());
  card = await openPlan(client);
  expect(radios(card("store")).map((r) => r.checked)).toEqual([false, true]);
  // The refused click left the other decision on its recommendation.
  expect(radios(card("loud")).map((r) => r.checked)).toEqual([true, false]);
  expect(screen.getByTestId("plan-next").dataset.left).toBe("1");
});

it("an author's pick on a shared plan, still waiting on a reviewer, reaches a teammate's reader, beside their own saved pick", async () => {
  // The teammate (u_me) voted already. Their reader reads what the Library holds, its own pick as "person".
  const library: Record<string, Record<string, string[]>> = { store: { a: ["u_me"] } };
  const { client } = pickEngine({ gate: inReview }, library);
  const card = await openPlan(client);
  await act(async () => fireEvent.click(radios(card("store"))[1]));
  expect((screen.getByTestId("plan-approve") as HTMLButtonElement).disabled).toBe(true);
  cleanup();

  const { design } = teammateDoc(async () => {});
  const read = (): SharedDesign => ({ ...design, decisions: design.decisions.map((d) => {
    const cast = library[d.id] ?? {};
    return { ...d, votes: Object.fromEntries(Object.entries(cast).map(([o, who]) => [o, who.map((w) => (w === "u_me" ? "person" : w))])),
      confirmed: Object.entries(cast).find(([, who]) => who.includes("u_me"))?.[0] ?? null };
  }) });
  const teammate: SharedDesignClient = {
    sharedDesign: async () => read(), writeSharedDesign: async () => read(),
    libraryPeople: async () => ({ people: [{ sub: "u_author", display_name: "Dana Okafor", email: "dana.okafor@example.test" }] }),
  };
  render(<SharedDesignReader client={teammate} docId={design.id} onBack={() => {}} />);
  const doc = await screen.findByTestId("plan-doc");
  const store = doc.querySelector<HTMLElement>("[data-testid=plan-decision][data-decision=store]")!;
  await waitFor(() => expect(within(store).getByTestId("plan-picks").textContent).toBe("You: A table · Dana Okafor: A queue"));
  expect(within(store).getByTitle("Dana Okafor").textContent).toBe("DO");
  expect(store.innerHTML).not.toContain("u_author");
  expect(store.dataset.state).toBe("decided");
  expect(screen.getByTestId("plan-next").dataset.left).toBe("2");
});

/* Shared for team review, one required reviewer still to sign. */
const inReview = { state: "waiting" as const, required: 1, signed: 0, waiting_on: ["u_dana"], reviewers: [{ sub: "u_dana", required: true, status: "waiting" as const }] };

/* The spine plan as a teammate who must sign it reads it from the Library; `answer` settles each write. */
function teammateDoc(answer: (tail: string) => Promise<void>) {
  const design: SharedDesign = { ...spine({ gate: { ...inReview, waiting_on: ["u_me"], reviewers: [{ sub: "u_me", required: true, status: "waiting", you: true }] }, threads: [] }),
    me: "u_me", author: "u_author", can_comment: true, can_suggest: true, can_sign_off: true, signed_off: false };
  const sent: [string, Record<string, unknown>][] = [];
  const client: SharedDesignClient = {
    sharedDesign: async () => design,
    writeSharedDesign: async (_doc, tail, body) => { sent.push([tail, body]); await answer(tail); return design; },
    libraryPeople: async () => ({ people: [] }),
  };
  return { design, sent, client };
}

it.each([
  ["the author", async () => {
    const plan = spine({ gate: inReview, threads: [] });
    const client: PlansClient & PlanDocClient & VisualsClient = { ...visuals, ...writes(plan), plan: async () => plan, decidePlan: async () => plan };
    render(<PlanReader client={client} visual={visual} onBack={() => {}} onChanged={() => {}} />);
    // Every pick made, Approve still waits on the reviewer's sign-off, and the sheet says who.
    return async () => {
      expect(within(screen.getByTestId("plan-left")).getByTestId("plan-signoffs")).toBeTruthy();
      const approve = screen.getByTestId("plan-approve") as HTMLButtonElement;
      expect([approve.dataset.gate, approve.disabled]).toEqual(["waiting", true]);
    };
  }],
  ["a teammate", async () => {
    const { design, sent, client } = teammateDoc(async () => {});
    render(<SharedDesignReader client={client} docId={design.id} onBack={() => {}} />);
    // Each pick went out as the teammate's vote, and their Sign off is the bar's action.
    return async () => {
      expect(sent.map(([tail, body]) => [tail, body.decision])).toEqual([["votes", "store"], ["votes", "loud"], ["votes", "reach"]]);
      expect((screen.getByTestId("plan-sign-off") as HTMLButtonElement).disabled).toBe(false);
    };
  }],
])("reads a shared spine plan, as %s, in the planning doc's layout", async (_who, open) => {
  const finish = await open();
  const doc = await screen.findByTestId("plan-doc");
  // The author's start on the recommendations; a teammate's vote is only the one they make.
  expect(within(doc).getAllByTestId("plan-decision").map(card => card.dataset.state))
    .toEqual(_who === "the author" ? ["decided", "decided", "open"] : ["open", "open", "open"]);
  expect([...within(doc).getByRole("region", { name: "Open questions" }).querySelectorAll<HTMLElement>("[data-testid=plan-decision]")].map((d) => d.dataset.decision)).toEqual(["reach"]);
  // Not the older reader: no review column, collapsed or open.
  expect(screen.queryByTestId("plan-review")).toBeNull();
  expect(screen.queryByTestId("plan-review-strip")).toBeNull();
  for (const id of ["store", "loud", "reach"]) {
    await act(async () => fireEvent.click(within(doc.querySelector<HTMLElement>(`[data-testid=plan-decision][data-decision=${id}]`)!).getAllByRole("radio")[0]));
  }
  expect(within(doc).getAllByTestId("plan-decision").map((a) => a.dataset.state)).toEqual(["decided", "decided", "decided"]);
  await finish();
});

it("shows a teammate's pick immediately and takes no second pick while one is out", async () => {
  let settle!: () => void;
  let answer: () => Promise<void> = () => new Promise<void>((resolve) => { settle = resolve; });
  const { design, sent, client } = teammateDoc(() => answer());
  render(<SharedDesignReader client={client} docId={design.id} onBack={() => {}} />);
  const doc = await screen.findByTestId("plan-doc");
  const card = (id: string) => doc.querySelector<HTMLElement>(`[data-testid=plan-decision][data-decision=${id}]`)!;
  const pick = (id: string) => act(async () => fireEvent.click(within(card(id)).getAllByRole("radio")[0]));

  // The first vote is visible while pending. A second pick cannot start until it settles.
  await pick("store");
  await pick("loud");
  expect(sent.map(([, body]) => body.decision)).toEqual(["store"]);
  expect([card("store").dataset.state, card("loud").dataset.state]).toEqual(["decided", "open"]);
  await act(async () => settle());
  expect(card("store").dataset.state).toBe("decided");

  // A vote the Library refuses leaves its decision open.
  answer = async () => { throw new DaemonError("upstream", "offline", 502); };
  await pick("loud");
  expect(card("loud").dataset.state).toBe("open");
  expect(screen.getByRole("alert")).toBeTruthy();
});

it("lays out the spine sections as the design does, and their words stay anchorable", async () => {
  const plan = spine();
  const client: PlansClient & PlanDocClient & VisualsClient = { ...visuals, ...writes(plan), plan: async () => plan, decidePlan: async () => plan };
  render(<PlanReader client={client} visual={visual} onBack={() => {}} onChanged={() => {}} />);
  const doc = await screen.findByTestId("plan-doc");
  const region = (name: string) => within(doc).getByRole("region", { name });
  expect(region("Goals and non-goals").querySelector("[data-layout=two]")?.children.length).toBe(2);
  expect(region("Alternatives considered").querySelectorAll("[data-layout=rows] dt").length).toBe(2);
  expect(region("Risks and what's hard to undo").querySelector("[data-layout=undo]")).toBeTruthy();
  expect(region("Rollout and tasks").querySelectorAll("[data-layout=steps] li").length).toBe(2);
  expect(region("Rollout and tasks").querySelectorAll("[data-layout=tasks] li").length).toBe(1);
  // A suggestion in a laid-out list still shows its new words beside the struck ones.
  expect(region("Risks and what's hard to undo").querySelector('del[data-thread="3"] + ins')?.textContent).toBe("Failing");
  // A suggestion in a paragraph, with a laid-out list after it: its new words once, at its range.
  const context = region("Context");
  expect([...context.querySelectorAll('ins[data-thread="4"]')].map((el) => [el.previousElementSibling?.getAttribute("data-thread"), el.textContent])).toEqual([["4", "Admins"]]);
  // A comment on an alternative's words is drawn on them inside its row.
  expect(region("Alternatives considered").querySelector('[data-layout=rows] dd [data-thread="2"]')?.textContent).toBe("machine");
});

async function openSpine(plan: Plan) {
  const client: PlansClient & PlanDocClient & VisualsClient = { ...visuals, ...writes(plan), plan: async () => plan, decidePlan: async () => plan };
  render(<PlanReader client={client} visual={visual} onBack={() => {}} onChanged={() => {}} />);
  await screen.findByTestId("plan-left");
  return screen.getByTestId("plan-doc");
}

/* A second comment, and a suggestion, on exactly the words comment 1 is on. */
const sameWords = (): Plan => {
  const plan = spine();
  const first = plan.threads![0];
  return { ...plan, threads: [...plan.threads!, { ...first, id: 5, text: "And Retry-After over 2h?" },
    { ...first, id: 6, kind: "suggestion", text: "", before: "outbox", after: "queue" }] };
};

it("puts every open thread in the page's margin, level with its words, the next one under it where they would overlap", async () => {
  // Comments 1 and 5 and suggestion 6 are on the same words, at 300; comment 2's are at 600. Each note is 40 tall.
  const rects = vi.spyOn(Element.prototype, "getBoundingClientRect").mockImplementation(function (this: Element) {
    return new DOMRect(0, this.matches('[data-threads~="1"]') ? 300 : this.matches('[data-threads~="2"]') ? 600 : 0, 50, 20);
  });
  const tall = vi.spyOn(HTMLElement.prototype, "offsetHeight", "get").mockImplementation(function (this: HTMLElement) { return this.dataset.note ? 40 : 0; });
  try {
    await openSpine(sameWords());
    const margin = screen.getByTestId("plan-margin");
    for (const id of [1, 2, 3, 4, 5, 6]) {
      expect(within(screen.getByTestId("plan-column")).queryByTestId(`thread-${id}`)).toBeNull();
      expect(within(margin).getByTestId(`thread-${id}`)).toBeTruthy();
    }
    const note = (key: string) => margin.querySelector<HTMLElement>(`[data-note=${key}]`)!;
    expect(note("t5").dataset.anchor).toBe('[data-threads~="5"]');
    expect([note("t1").style.top, note("t5").style.top, note("t6").style.top, note("t2").style.top]).toEqual(["300px", "356px", "412px", "600px"]);
  } finally {
    rects.mockRestore();
    tall.mockRestore();
  }
});

it.each([
  ["a second comment", 5],
  ["a suggestion", 6],
])("following %s on words other threads are on too lights the words as its own and ties its note to them", async (_what, id) => {
  const doc = await openSpine(sameWords());
  const connector = () => screen.getByTestId("comment-connectors").querySelector(`[data-for="t${id}"]`);
  expect(connector()).toBeNull();
  fireEvent.click(screen.getByTestId(`thread-${id}`));
  expect(doc.querySelector<HTMLElement>(`[data-threads~="${id}"]`)?.dataset).toMatchObject({ lit: "true", thread: String(id) });
  expect(connector()).toBeTruthy();
});

it("hovering an unfollowed margin note connects its words without lighting them as followed", async () => {
  const doc = await openSpine(spine());
  const words = (id: number) => doc.querySelector<HTMLElement>(`[data-threads~="${id}"]`)!;
  fireEvent.click(screen.getByTestId("thread-1"));
  fireEvent.mouseEnter(screen.getByTestId("thread-2"));

  expect(words(1).dataset.lit).toBe("true");
  expect(screen.getByTestId("comment-connectors").querySelector('[data-for="t2"]')).toBeTruthy();
  expect(words(2).dataset.lit).toBeUndefined();
  expect(words(2).dataset.hovered).toBe("true");
});

it("marks the explicit change request from an optional reviewer on the author's plan", async () => {
  const plan = spine();
  const overview = { ...plan.threads![0], anchor: { kind: "section" as const, section: "lede" } };
  await openSpine({ ...plan,
    gate: { state: "waiting", required: 1, signed: 0, change_request_threads: [2], reviewers: [
      { sub: "maya", required: false, status: "changes_requested" },
      { sub: "priya", required: true, status: "waiting" },
    ] },
    threads: [
      { ...overview, id: 1, author: "teammate:maya", at: 4 },
      { ...overview, id: 2, author: "teammate:maya", at: 2 },
      { ...plan.threads![0], id: 3, author: "teammate:maya", at: 3 },
      { ...overview, id: 4, author: "teammate:priya", at: 4 },
    ],
  });

  expect(screen.getByTestId("plan-status").querySelector('[data-stage="changes-requested"]')).toBeTruthy();
  const marker = (id: number) => screen.getByTestId(`thread-${id}`).dataset.request;
  expect(marker(2)).toBe("true");
  for (const id of [1, 3, 4]) expect(marker(id)).toBeUndefined();

  // The toolbar's comments button counts every unresolved thread and marks the change request.
  const comments = screen.getByTestId("plan-comments-button");
  expect(comments.dataset.count).toBe("4");
  expect(comments.dataset.request).toBe("true");
});

it("groups resolved threads at each section heading and returns a reopened thread to the margin", async () => {
  const [first, second] = spine().threads!;
  let plan = spine({ threads: [
    { ...first, status: "resolved", resolved_by: "person", resolved_at: 2, author: "teammate:maya" },
    { ...first, id: 5, status: "resolved" },
    { ...second, status: "resolved" },
  ] });
  const client = {
    ...visuals, ...writes(plan), plan: async () => plan, decidePlan: async () => plan,
    resolvePlanThread: async (_id: string, thread: number, resolved: boolean) => {
      plan = { ...plan, threads: plan.threads!.map((t) => t.id === thread ? { ...t, status: resolved ? "resolved" : "open" } : t) };
      return plan;
    },
  };
  render(<PlanReader client={client} visual={visual} onBack={() => {}} onChanged={() => {}} />);
  const margin = await screen.findByTestId("plan-margin");
  const groups = within(margin).getAllByRole("button", { expanded: false });
  expect(groups.map((group) => group.closest("aside")?.dataset.anchor)).toEqual([
    '[id="plan-title-proposed-design"]', '[id="plan-title-alternatives"]',
  ]);
  expect(within(margin).queryAllByRole("note")).toHaveLength(0);
  fireEvent.click(groups[0]);
  expect(groups[0].getAttribute("aria-expanded")).toBe("true");
  expect(within(margin).getAllByRole("note").map((note) => note.dataset.status)).toEqual(["resolved", "resolved"]);
  const thread = within(margin).getByTestId("thread-1");
  fireEvent.click(within(thread).getByRole("button", { expanded: false }));
  expect(thread.querySelector("blockquote")).toBeTruthy();
  fireEvent.click(within(thread).getByRole("button", { name: "Reopen" }));
  await waitFor(() => expect(within(margin).getByTestId("thread-1").dataset.status).toBe("open"));
  expect(within(margin).queryByTestId("thread-2")).toBeNull();
});

it.each([
  { role: "viewer", comment: false },
  { role: "commenter", comment: true },
])("a shared $role can read resolved threads with Reopen governed by access and authorship", async ({ comment }) => {
  const { client, design } = teammateDoc(async () => {});
  const [thread] = spine().threads!;
  design.can_comment = comment;
  design.can_suggest = comment;
  design.threads = [
    { ...thread, status: "resolved" },
    { ...thread, id: 5, author: "u_author", status: "resolved", resolved_by: "u_resolver", resolved_by_name: "Maya Okafor" },
  ];
  render(<SharedDesignReader client={client} docId={design.id} onBack={() => {}} />);
  const margin = await screen.findByTestId("plan-margin");
  fireEvent.click(within(margin).getByRole("button", { expanded: false }));
  const own = within(within(margin).getByTestId("thread-1"));
  const other = within(within(margin).getByTestId("thread-5"));
  fireEvent.click(own.getByRole("button", { expanded: false }));
  fireEvent.click(other.getByRole("button", { expanded: false }));
  expect(own.getByRole("button", { expanded: true })).toBeTruthy();
  expect(other.getByRole("button", { expanded: true })).toBeTruthy();
  expect(other.getByText("Maya Okafor")).toBeTruthy();
  expect(!!own.queryByRole("button", { name: "Reopen" })).toBe(comment);
  expect(other.queryByRole("button", { name: "Reopen" })).toBeNull();
});

it("the comments button hides the margin and widens the text, remembered across reopening, until underlined words bring it back", async () => {
  localStorage.removeItem(COMMENTS_HIDDEN_KEY);
  try {
    const plan = spine({ threads: [...spine().threads!, { ...spine().threads![0], id: 5, status: "resolved" }] });
    await openSpine(plan);
    const button = () => screen.getByTestId("plan-comments-button");
    const page = () => screen.getByTestId("plan-page");
    const measure = () => screen.getByTestId("plan-column").style.getPropertyValue("--measure");
    // Resolved threads don't count, and no reviewer asked for changes.
    expect(button().dataset.count).toBe("4");
    expect(button().dataset.request).toBeUndefined();
    expect(page().dataset.comments).toBe("shown");
    const shownMeasure = measure();

    fireEvent.click(button());
    expect(page().dataset.comments).toBe("hidden");
    expect(screen.queryByTestId("plan-margin")).toBeNull();
    expect(parseFloat(measure())).toBeGreaterThan(parseFloat(shownMeasure));

    // Reopened, the doc keeps the person's choice.
    cleanup();
    const doc = await openSpine(plan);
    expect(page().dataset.comments).toBe("hidden");
    expect(screen.queryByTestId("plan-margin")).toBeNull();

    // Clicking commented words brings the margin back, at their thread.
    const words = () => doc.querySelector<HTMLElement>('[data-threads~="2"]')!;
    fireEvent.click(words());
    expect(page().dataset.comments).toBe("shown");
    expect(within(screen.getByTestId("plan-margin")).getByTestId("thread-2")).toBeTruthy();
    expect(words().dataset.lit).toBe("true");
  } finally {
    localStorage.removeItem(COMMENTS_HIDDEN_KEY);
  }
});

it("with comments hidden, a comment started from a highlight is scrolled to, and a typed suggestion still sends", async () => {
  localStorage.setItem(COMMENTS_HIDDEN_KEY, "1");
  const scrolled: Element[] = [];
  // jsdom has no scrollIntoView: the reader calls it where the browser has it.
  Object.defineProperty(Element.prototype, "scrollIntoView", { configurable: true, value(this: Element) { scrolled.push(this); } });
  try {
    const sent: unknown[] = [];
    const plan = spine({ threads: [] });
    const client: PlansClient & PlanDocClient & VisualsClient = { ...visuals, ...writes(plan), plan: async () => plan, decidePlan: async () => plan,
      suggestPlan: async (_id, rev, change, text) => { sent.push([rev, change, text]); return plan; } };
    render(<PlanReader client={client} visual={visual} onBack={() => {}} onChanged={() => {}} />);
    await screen.findByTestId("plan-left");
    const doc = screen.getByTestId("plan-doc");
    const highlight = () => {
      const words = doc.querySelector("#plan-context [data-o]")!.firstChild!;
      const range = document.createRange();
      range.setStart(words, 0);
      range.setEnd(words, 5);
      window.getSelection()!.removeAllRanges();
      window.getSelection()!.addRange(range);
      fireEvent.mouseUp(doc);
    };

    highlight();
    fireEvent.click(within(screen.getByRole("toolbar", { name: "For the highlighted text" })).getByRole("button", { name: "Comment" }));
    expect(screen.getByTestId("plan-page").dataset.comments).toBe("shown");
    const note = screen.getByTestId("plan-margin").querySelector("[data-note=draft]")!;
    expect(scrolled).toContain(note);
    fireEvent.click(within(screen.getByTestId("thread-draft")).getByRole("button", { name: "Cancel" }));

    // A suggestion typed on the page, then the comments hidden: the bar's Send still sends it.
    highlight();
    const editor = await openContextSuggestion();
    await act(async () => editor.dispatch(editor.state.replaceSelection("Admins")));
    // A new selection in source view must not replace an edit with no optional reason.
    fireEvent.click(screen.getByRole("button", { name: /Suggesting/ }));
    fireEvent.click(screen.getByTestId("doc-markdown-switch"));
    const source = screen.getByTestId("doc-markdown").querySelector('[data-section="context"]')!;
    const selection = document.createRange();
    selection.selectNodeContents(source);
    window.getSelection()!.removeAllRanges();
    window.getSelection()!.addRange(selection);
    fireEvent.mouseUp(doc);
    fireEvent.click(doc.querySelector<HTMLElement>('[data-action="comment"]')!);
    expect(screen.getByTestId("plan-suggest-box")).toBeTruthy();
    fireEvent.click(screen.getByTestId("plan-comments-button"));
    expect(screen.getByTestId("plan-page").dataset.comments).toBe("hidden");
    await act(async () => fireEvent.click(within(screen.getByTestId("plan-verdict")).getByRole("button", { name: "Send 1 suggestion" })));
    expect(sent).toEqual([[1, { section: "context", start: 0, before: "Team", after: "Admin" }, ""]]);
  } finally {
    delete (Element.prototype as { scrollIntoView?: unknown }).scrollIntoView;
    localStorage.removeItem(COMMENTS_HIDDEN_KEY);
  }
});

it("a reviewer's comment on the overview's words opens in the margin at those words", async () => {
  const { design, client } = teammateDoc(async () => {});
  render(<SharedDesignReader client={client} docId={design.id} onBack={() => {}} />);
  const doc = await screen.findByTestId("plan-doc");
  const words = doc.querySelector("#plan-lede [data-o]")!.firstChild!;
  const range = document.createRange();
  range.setStart(words, 0);
  range.setEnd(words, 7);
  window.getSelection()!.removeAllRanges();
  window.getSelection()!.addRange(range);
  fireEvent.mouseUp(doc);
  fireEvent.click(within(screen.getByRole("toolbar")).getByRole("button", { name: "Comment" }));
  const draft = screen.getByTestId("plan-margin").querySelector<HTMLElement>("[data-note=draft]")!;
  expect(draft.dataset.anchor).toBe("[data-sel]");
  expect(within(draft).getByTestId("thread-draft")).toBeTruthy();
  expect(screen.getByTestId("comment-connectors").querySelector('[data-for="draft"]')).toBeTruthy();
});

const why = { id: 9, kind: "comment" as const, rev: 1, author: "person", text: "Why?", status: "open" as const, at: 1 };
it.each([
  ["a code block with no note beside it", "open-questions", "None.\n\n```\nbackoff = min(header, 7200)\n```", "pre", [], true],
  ["a code block with a note beside it", "open-questions", "None.\n\n```\nbackoff = min(header, 7200)\n```", "pre",
    [{ ...why, anchor: { kind: "text" as const, section: "open-questions", start: 0, end: 4, quote: "None", state: "current" as const } }], false],
  ["an alternatives table, laid out as rows, with no note beside it", "alternatives", "| Option | Why not |\n|---|---|\n| Polling | Every team runs a cron job |", "[data-layout=rows]", [], true],
])("%s runs into the margin only then", async (_what, section, markdown, selector, threads, wide) => {
  const plan = spine({ decisions: [], threads, sections: spine().sections.map((s) => (s.id === section ? { ...s, markdown } : s)) });
  const doc = await openSpine(plan);
  const block = doc.querySelector(`[id="plan-${section}"] ${selector}`)!;
  expect(block.hasAttribute("data-widens")).toBe(true);
  expect(block.hasAttribute("data-wide")).toBe(wide);
});

it("the plan's title in the toolbar goes to a section, and is plain in the Markdown view, which has none to go to", async () => {
  const scrolled: Element[] = [];
  // jsdom has no scrollIntoView: the reader calls it where the browser has it.
  Object.defineProperty(Element.prototype, "scrollIntoView", { configurable: true, value(this: Element) { scrolled.push(this); } });
  try {
    const doc = await openSpine(spine({ threads: [] }));
    fireEvent.click(screen.getByRole("button", { name: visual.title }));
    fireEvent.click(within(screen.getByTestId("plan-sections-menu")).getByRole("button", { name: /Risks/ }));
    expect(scrolled).toContain(doc.querySelector("#plan-risks"));

    fireEvent.click(screen.getByRole("button", { name: /Viewing/ }));
    fireEvent.click(screen.getByTestId("doc-markdown-switch"));
    expect(screen.queryByRole("button", { name: visual.title })).toBeNull();
    expect(screen.getByRole("heading", { level: 2, name: visual.title })).toBeTruthy();
  } finally {
    delete (Element.prototype as { scrollIntoView?: unknown }).scrollIntoView;
  }
});

it("keeps a past revision on the page while history is open, with Approve off until back at the latest", async () => {
  const plan = spine({ decisions: [], threads: [], rev: 2 });
  const comparison: DocRevisionComparison = {
    revision: { ...plan, rev: 1, sections: [{ id: "context", title: "Context", markdown: "Teams polled." }] },
    previous: { ...plan, rev: 1, sections: [{ id: "context", title: "Context", markdown: "Teams polled." }] },
    changes: [],
  };
  const client = {
    ...visuals, ...writes(plan), plan: async () => plan, decidePlan: async () => plan,
    planHistory: async () => ({ events: [{ id: "r1", kind: "revision" as const, actor: "supervisor", at: 1, rev: 1, version: null }] }),
    planRevisionChanges: async () => comparison,
  };
  render(<PlanReader client={client} visual={visual} onBack={() => {}} onChanged={() => {}} />);
  await screen.findByTestId("plan-design-doc");
  fireEvent.click(screen.getByTestId("plan-rev").closest("button")!);
  await act(async () => {});
  await act(async () => fireEvent.click(within(screen.getByTestId("doc-history")).getByRole("button")));
  const pane = screen.getByTestId("plan-doc");
  expect(screen.getByTestId("plan-rev").getAttribute("aria-pressed")).toBe("true");
  expect(within(pane).getByRole("region", { name: "Revision comparison" })).toBeTruthy();
  expect((screen.getByTestId("plan-approve") as HTMLButtonElement).disabled).toBe(true);
  fireEvent.click(screen.getByTestId("plan-rev"));
  expect(within(pane).queryByRole("region", { name: "Revision comparison" })).toBeNull();
  expect((screen.getByTestId("plan-approve") as HTMLButtonElement).disabled).toBe(false);
});

it("keeps the older revision viewable and explains why an open Library draft blocks restore", async () => {
  const plan = spine({
    decisions: [], threads: [], rev: 2,
    gate: { state: "waiting", reason: null, live: true, required: 0, signed: 0, waiting_on: [] },
  });
  const client = {
    ...visuals, ...writes(plan), plan: async () => plan, decidePlan: async () => plan,
    planHistory: async () => ({ events: [{ id: "r1", kind: "revision" as const, actor: "supervisor", at: 1, rev: 1, version: null }] }),
    planRevisionChanges: async () => ({ revision: { ...plan, rev: 1 }, previous: null, changes: [] }),
    restorePlan: async () => plan,
  };
  render(<PlanReader client={client} visual={visual} onBack={() => {}} onChanged={() => {}} />);
  await screen.findByTestId("plan-design-doc");
  fireEvent.click(screen.getByTestId("plan-rev").closest("button")!);
  await act(async () => {});

  const history = screen.getByRole("region", { name: "History" });
  const view = within(history).getByRole<HTMLButtonElement>("button");
  await act(async () => fireEvent.click(view));
  const restore = screen.getByRole<HTMLButtonElement>("button", { name: "Restore" });
  expect(view.disabled).toBe(false);
  expect(restore.disabled).toBe(true);
  const reason = document.getElementById(restore.getAttribute("aria-describedby")!);
  expect(history.contains(reason)).toBe(true);
  expect(reason?.textContent?.trim()).toBeTruthy();
  fireEvent.click(restore);
  expect(within(history).queryByRole("dialog")).toBeNull();
});

it("enables restore on a live draft when the Library offers live_restore", async () => {
  const plan = spine({
    decisions: [], threads: [], rev: 2, phase: "draft",
    gate: { state: "waiting", reason: null, live: true, live_restore: true, required: 0, signed: 0, waiting_on: [] },
  });
  const restored: unknown[] = [];
  const client = {
    ...visuals, ...writes(plan), plan: async () => plan, decidePlan: async () => plan,
    planHistory: async () => ({ events: [{ id: "r1", kind: "revision" as const, actor: "supervisor", at: 1, rev: 1, version: null }] }),
    planRevisionChanges: async () => ({ revision: { ...plan, rev: 1 }, previous: null, changes: [] }),
    restorePlan: async (_id: string, rev: number, from: number) => { restored.push([rev, from]); return plan; },
  };
  render(<PlanReader client={client} visual={visual} onBack={() => {}} onChanged={() => {}} />);
  await screen.findByTestId("plan-design-doc");
  fireEvent.click(screen.getByTestId("plan-rev").closest("button")!);
  await act(async () => {});

  const history = screen.getByRole("region", { name: "History" });
  const view = within(history).getByRole<HTMLButtonElement>("button");
  await act(async () => fireEvent.click(view));
  const restore = screen.getByRole<HTMLButtonElement>("button", { name: "Restore" });
  expect(restore.disabled).toBe(false);
  expect(restore.getAttribute("aria-describedby")).toBeNull();
  fireEvent.click(restore);
  const dialog = within(history).getByRole("dialog");
  await act(async () => fireEvent.click(within(dialog).getAllByRole("button").at(-1)!));
  expect(restored).toEqual([[2, 1]]);
});

it("a Library editor who isn't the author can restore into a live draft that offers live_restore", async () => {
  const { design } = teammateDoc(async () => {});
  const live: SharedDesign = { ...design, rev: 2, decisions: [], threads: [], can_edit: true, phase: "draft", version: null, versions: undefined,
    gate: { state: "waiting", reason: null, live: true, live_restore: true, required: 0, signed: 0, waiting_on: [] } };
  const restored: unknown[] = [];
  const client: SharedDesignClient = {
    sharedDesign: async () => live, writeSharedDesign: async () => live, libraryPeople: async () => ({ people: [] }),
    sharedDesignHistory: async () => ({ events: [{ id: "r1", kind: "revision" as const, actor: "supervisor", at: 1, rev: 1, version: null }] }),
    sharedDesignRevisionChanges: async () => ({ revision: { ...live, rev: 1 }, previous: null, changes: [] }),
    restoreSharedDesign: async (_id: string, rev: number, from: number) => { restored.push([rev, from]); return live; },
  };
  render(<SharedDesignReader client={client} docId={live.id} onBack={() => {}} />);
  await screen.findByTestId("plan-design-doc");
  fireEvent.click(screen.getByTestId("plan-rev").closest("button")!);
  await act(async () => {});

  const history = screen.getByRole("region", { name: "History" });
  const view = within(history).getByRole<HTMLButtonElement>("button");
  await act(async () => fireEvent.click(view));
  const restore = screen.getByRole<HTMLButtonElement>("button", { name: "Restore" });
  expect(restore.disabled).toBe(false);
  fireEvent.click(restore);
  const dialog = within(history).getByRole("dialog");
  await act(async () => fireEvent.click(within(dialog).getAllByRole("button").at(-1)!));
  expect(restored).toEqual([[2, 1]]);
});

it("a suggestion typed before opening a past revision isn't sent from that revision's view", async () => {
  const plan = spine({ decisions: [], threads: [], rev: 2 });
  const sent: unknown[] = [];
  const comparison: DocRevisionComparison = { revision: { ...plan, rev: 1 }, previous: { ...plan, rev: 1 }, changes: [] };
  const client = {
    ...visuals, ...writes(plan), plan: async () => plan, decidePlan: async () => plan,
    suggestPlan: async (_id: string, rev: number, change: unknown, text: string) => { sent.push([rev, change, text]); return plan; },
    planHistory: async () => ({ events: [{ id: "r1", kind: "revision" as const, actor: "supervisor", at: 1, rev: 1, version: null }] }),
    planRevisionChanges: async () => comparison,
  };
  render(<PlanReader client={client} visual={visual} onBack={() => {}} onChanged={() => {}} />);
  await screen.findByTestId("plan-design-doc");
  const doc = screen.getByTestId("plan-doc");
  const words = doc.querySelector("#plan-context [data-o]")!.firstChild!;
  const range = document.createRange();
  range.setStart(words, 0);
  range.setEnd(words, 5);
  window.getSelection()!.removeAllRanges();
  window.getSelection()!.addRange(range);
  fireEvent.mouseUp(doc);
  const editor = await openContextSuggestion();
  await act(async () => editor.dispatch(editor.state.replaceSelection("Admins")));

  fireEvent.click(screen.getByTestId("plan-rev").closest("button")!);
  await act(async () => {});
  await act(async () => fireEvent.click(within(screen.getByTestId("doc-history")).getByRole("button")));
  expect(within(doc).getByRole("region", { name: "Revision comparison" })).toBeTruthy();
  const send = within(screen.getByTestId("plan-verdict")).getByRole<HTMLButtonElement>("button", { name: "Send 1 suggestion" });
  expect(send.disabled).toBe(true);
  await act(async () => fireEvent.click(send));
  expect(sent).toEqual([]);
  // The draft is kept for this plan: discarded so it doesn't carry into the next doc opened.
  fireEvent.click(within(screen.getByTestId("plan-verdict")).getByRole("button", { name: "Discard all" }));
});

it("keeps a thread and its reply beneath the paragraph it discusses", () => {
  const actions = { reply: async () => true, resolve: async () => true, accept: async () => true, reject: async () => true };
  const thread = spine().threads![0];
  const notes = [{ key: "thread", anchor: "#anchor", node: <MarginNote thread={thread} busy={false} canJudge canReply canResolve actions={actions} lit={false} /> }];
  render(<Annotated notes={notes}><p data-testid="paragraph"><span id="anchor">Text</span></p><p>More text</p></Annotated>);
  const placement = screen.getByTestId("paragraph").nextElementSibling as HTMLElement;
  fireEvent.click(within(placement).getByRole("button", { name: "Reply" }));
  expect(within(placement).getByRole("textbox")).toBeTruthy();
});

it("draws a mermaid section as an svg, and shows its source when it can't be drawn", async () => {
  const withFigure = (markdown: string) => spine({ sections: spine().sections.map((s) => (s.id === "architecture" ? { ...s, kind: "mermaid" as const, markdown, caption: "Flow" } : s)) });
  const drawn = withFigure("flowchart LR\n  A-->B");
  const client: PlansClient & PlanDocClient & VisualsClient = { ...visuals, ...writes(drawn), plan: async () => drawn, decidePlan: async () => drawn };
  const view = render(<PlanReader client={client} visual={visual} onBack={() => {}} onChanged={() => {}} />);
  const figure = (doc: HTMLElement) => doc.querySelector<HTMLElement>("[data-diagram=architecture]")!;
  const doc = await screen.findByTestId("plan-doc");
  await waitFor(() => expect(figure(doc).querySelector("svg")).toBeTruthy());
  expect(figure(doc).querySelector("pre, code")).toBeNull();
  expect(figure(doc).querySelector("figcaption")?.textContent).toContain("Flow");
  view.unmount();

  const broken = withFigure("flowchart LR\n  broken -->");
  const failing: PlansClient & PlanDocClient & VisualsClient = { ...visuals, ...writes(broken), plan: async () => broken, decidePlan: async () => broken };
  render(<PlanReader client={failing} visual={visual} onBack={() => {}} onChanged={() => {}} />);
  const failedDoc = await screen.findByTestId("plan-doc");
  await waitFor(() => expect(figure(failedDoc).querySelector("pre")?.textContent).toContain("broken -->"));
  expect(figure(failedDoc).querySelector("svg")).toBeNull();
  // Nothing mermaid left in the page outside the figure.
  expect(document.querySelector("[data-error]")).toBeNull();
  expect(document.querySelector('[id*="doc-mermaid"]')).toBeNull();
});

it("shows the author's live board once the planning doc is approved", async () => {
  const plan = spine({ state: "approved", verdict: { approved: true, at: 2, rev: 1, picks: { store: "a", loud: "a", reach: "b" } } });
  const client: PlansClient & PlanDocClient & VisualsClient = { ...visuals, ...writes(plan), plan: async () => plan, decidePlan: async () => plan };
  render(<PlanReader client={client} visual={visual} onBack={() => {}} onChanged={() => {}} />);
  expect((await screen.findByTestId("plan-next")).dataset.state).toBe("approved");
  expect(within(screen.getByRole("region", { name: "Plan board" })).getByTestId("task-outbox")).toBeTruthy();
  expect(screen.queryByTestId("plan-board-progress")).toBeNull();
});
