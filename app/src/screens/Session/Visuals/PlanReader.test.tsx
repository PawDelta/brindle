import { inTestStore } from "../../../test/harness";
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { EditorView } from "@codemirror/view";
import { afterEach, expect, it, vi } from "vitest";
import { DaemonError, type AccountInfo, type DaemonClient, type DesignShareLink, type DocRevisionComparison, type DocScope, type LibraryPerson, type Plan, type ShareQueued, type VisualDTO } from "../../../api/client";
import type { PlanReplyDTO } from "../../../api/schema";
import { createAppStore } from "../../../store/store";
import { StoreContext } from "../../../store/useStore";
import { Avatar } from "./PlanCards";
import { changeBetween } from "./DocText";
import { PlanReader, REVIEW_COLLAPSED_KEY } from "./PlanReader";
import { savePlanDraft } from "./planDrafts";
import { SharedDesignReader } from "./SharedDesignReader";
import type { PlanDocClient, PlanSharingClient, PlansClient, VisualsClient } from "./client";
import { atPhase, versionReply, versionSteps } from "../../../test/planSteps";

afterEach(() => {
  cleanup();
  vi.useRealTimers();
  localStorage.removeItem(REVIEW_COLLAPSED_KEY);
  // An unsent comment outlives its reader, and its highlight would split the next test's text.
  savePlanDraft({ app: null, doc: JSON.stringify([visual.id, null]) }, "comment", null);
});

it("shows the signed-in person's initials from their name, and the email's first letter when there is no name", () => {
  const store = createAppStore();
  store.dispatch({ type: "account", account: { signed_in: true, name: "Hannah Lerner", email: "hannah@example.test" } });
  const view = render(inTestStore(<Avatar who="person" />, store));
  expect(screen.getByTitle("You").textContent).toBe("HL");
  view.unmount();
  store.dispatch({ type: "account", account: { signed_in: true, name: null, email: "hannah@example.test" } });
  render(inTestStore(<Avatar who="person" />, store));
  expect(screen.getByTitle("You").textContent).toBe("H");
  // A teammate known only by an email gets that email's first letter; a named one, their initials.
  render(inTestStore(<><Avatar who="maya.chen@example.test" /><Avatar who="Ravi Shah" /></>, store));
  expect(screen.getByTitle("maya.chen@example.test").textContent).toBe("M");
  expect(screen.getByTitle("Ravi Shah").textContent).toBe("RS");
  render(<><Avatar who="David Michael Jones" /><Avatar who="63a34f9d" /></>);
  expect(screen.getByTitle("David Michael Jones").textContent).toBe("DJ");
  expect(screen.getByTitle("63a34f9d").textContent).toBe("?");
});

it.each(["shared", "author"])("keeps reviewers in Share and bounds the %s reader's named comments and header", async (reader) => {
  const name = `David ${"Longsurname".repeat(12)} Jones`;
  const decisionTitle = "Longdecision".repeat(30);
  const plan = doc(1, "Read this", { title: "Longtitle".repeat(40),
    decisions: [{ id: "long", title: decisionTitle, options: [{ id: "a", label: "Longoption".repeat(30) }], votes: { a: ["teammate:63a34f9d"] } }],
    gate: { state: "waiting", required: 1, signed: 0, waiting_on: ["63a34f9d"], reviewers: [{ sub: "63a34f9d", required: true, status: "waiting" }] },
    threads: [{ id: 1, rev: 1, author: name, author_name: name, at: 1, text: "Comment", kind: "comment", status: "open", anchor: { kind: "section", section: "summary", state: "current" } }] });
  const client = { ...visuals, ...docWrites(() => plan), plan: async () => plan, decidePlan: async () => plan,
    sharePlan: async () => plan, setPlanReviewers: async () => plan, syncPlan: async () => plan, signOffPlan: async () => plan, overridePlanPolicy: async () => plan, docScopes: async () => ({ scopes: [] }),
    sharedDesign: async () => ({ ...plan, me: "me", author: "63a34f9d" }), writeSharedDesign: async () => ({ ...plan, me: "me" }),
    libraryPeople: async () => ({ people: [{ sub: "63a34f9d", email: "david@example.test", first_name: "David", last_name: name.slice(6), name: "Dave" }] }) };
  // Flush the document and directory reads before inspecting the reader.
  await act(async () => {
    render(reader === "shared" ? <SharedDesignReader client={client} docId={plan.id} onBack={() => {}} />
      : <PlanReader client={client} visual={visual} onBack={() => {}} onChanged={() => {}} />);
  });
  const share = screen.getByRole("button", { name: "Share" });
  expect(share.getAttribute("aria-label")).toBe("Share");
  expect(share.textContent).toBe("");
  expect(share.querySelector("svg")).toBeTruthy();
  expect(screen.getByTestId("plan-status").querySelector("span[style]")).toBeNull();
  expect(screen.getByTestId("plan-doc").querySelector("dt")).toBeNull();
  expect(screen.getByRole("heading", { level: 1 }).className).toContain("[overflow-wrap:anywhere]");
  const comment = screen.getByTestId("thread-1");
  expect(comment.querySelector("span[style][title]")?.textContent).toBe("DJ");
  expect(within(comment).getByText(name).className).toContain("truncate");
  const decision = screen.getByRole("radiogroup", { name: decisionTitle });
  expect(decision.className).toContain("[overflow-wrap:anywhere]");
  expect(within(decision).getByTitle(name).textContent).toBe("DJ");
});

it("shows an author's local comment waiting until the shared plan syncs", async () => {
  const plan = doc(1, "Read this", { threads: [{ id: 4, rev: 1, author: "person", at: 1, text: "Check this",
    kind: "comment", status: "open", anchor: { kind: "section", section: "summary" } }] });
  const change = { client_id: "local-4", tail: "/comments", body: { thread_item: 4 } };
  const open = (state: "waiting" | "sent") => {
    const shown = { ...plan, outbox: [{ ...change, state }] };
    const client = { ...visuals, ...docWrites(() => shown), plan: async () => shown, decidePlan: async () => shown };
    return <PlanReader client={client} visual={visual} onBack={() => {}} onChanged={() => {}} />;
  };
  const view = render(open("waiting"));
  const comment = await screen.findByText("Check this");
  expect(comment.dataset.state).toBe("waiting");
  await act(async () => view.rerender(open("sent")));
  expect(screen.getByText("Check this").dataset.state).toBe("sent");
});

/* Who reviews the doc, and sharing it, open over the page from the toolbar's Share. */
const openShare = async () => fireEvent.click(await screen.findByRole("button", { name: "Share" }));

it.each([true, false])("shows the appropriate Share surface for a reviewer with can_edit=%s", async (canEdit) => {
  const me = "63a34f9d";
  const plan = { ...doc(1, "Read this"), me, can_edit: canEdit,
    gate: { state: "waiting" as const, required: 1, signed: 0, waiting_on: [me], reviewers: [{ sub: me, required: true, status: "waiting" as const }] } };
  const client = { sharedDesign: async () => plan, writeSharedDesign: async () => plan, libraryPeople: async () => ({ people: [] }) };
  const store = createAppStore();
  const account = { signed_in: true, first_name: "David", last_name: "Jones", name: "Other Name", email: "david@example.test" };
  store.dispatch({ type: "account", account });
  render(inTestStore(<SharedDesignReader client={client} docId={plan.id} onBack={() => {}} />, store));
  await openShare();
  if (!canEdit) {
    expect(screen.getByRole("dialog", { name: "Share" }).dataset.state).toBe("viewer");
    expect(screen.queryByRole("complementary", { name: "Share" })).toBeNull();
    fireEvent.keyDown(window, { key: "Escape" });
    expect(screen.queryByRole("dialog", { name: "Share" })).toBeNull();
    return;
  }
  const row = screen.getByTestId(`share-person-${me}`);
  expect(row.querySelector(".av")?.textContent).toBe("DJ");
  expect(row.dataset.state).toBe("waiting");
  expect(within(screen.getByTestId("plan-share")).queryByTestId("share-search")).toBeNull();
  act(() => store.dispatch({ type: "account", account: { signed_in: true, name: "Maya Chen", email: account.email } }));
  expect(row.querySelector(".av")?.textContent).toBe("MC");
  act(() => store.dispatch({ type: "account", account: { signed_in: true, email: account.email } }));
  expect(row.querySelector(".av")?.textContent).toBe("D");
});

const visual: VisualDTO = { id: "v_plan", session: "boss", title: "Presets", by: "supervisor", kind: "plan", rev: 1, kept: false, unread: false, created_at: 1 };
const visuals: VisualsClient = {
  visuals: async () => [visual], answerVisual: async () => visual, dismissVisual: async () => visual,
  keepVisual: async () => visual, unkeepVisual: async () => visual, markVisualRead: async () => {},
};
/* The doc's writes and the version steps, each answering with the plan `now` gives. */
const docWrites = (now: () => Plan) => ({
  commentPlan: async () => now(), replyPlan: async () => now(), resolvePlanThread: async () => now(), suggestPlan: async () => now(),
  acceptPlanSuggestion: async () => now(), rejectPlanSuggestion: async () => now(), editPlan: async () => now(), confirmPlan: async () => now(),
  ...versionSteps(now),
}) satisfies PlanDocClient;

it.each(["author", "shared"])("opens %s history through the reader and shows the selected changes in the document pane", async (reader) => {
  vi.useFakeTimers({ toFake: ["setInterval", "clearInterval"] });
  const plan = doc(3, "Latest passage.");
  const comparison: DocRevisionComparison = {
    revision: { ...plan, rev: 2, sections: [{ id: "summary", title: "Summary", markdown: "Revised passage." }] },
    previous: { ...plan, rev: 1, sections: [{ id: "summary", title: "Summary", markdown: "Earlier passage." }] },
    changes: [{ section: "summary", before: { title: "Summary", markdown: "Earlier passage." }, after: { title: "Summary", markdown: "Revised passage." },
      spans: [{ kind: "replace", before_start: 0, before_end: 7, start: 0, end: 7, before: "Earlier", after: "Revised" }] }],
  };
  const history = async () => ({ events: [{ id: "r2", kind: "revision" as const, actor: "person", at: 2, rev: 2, version: null }] });
  let finishComparison!: (value: DocRevisionComparison) => void;
  const revisionChanges = () => new Promise<DocRevisionComparison>((resolve) => { finishComparison = resolve; });
  let reads = 0;
  const verdicts: number[] = [];
  const client = {
    ...visuals, ...docWrites(() => plan), plan: async () => { reads++; return { ...plan }; },
    decidePlan: async (_id: string, verdict: { rev: number }) => { verdicts.push(verdict.rev); return plan; },
    // The author approves the version out for approval, the revision on screen.
    approvePlanVersion: async () => { verdicts.push(plan.rev); return versionReply(plan); },
    planHistory: history, planRevisionChanges: revisionChanges,
    sharedDesign: async () => { reads++; return { ...plan, me: "me", author: "author", can_comment: true, can_suggest: true, can_sign_off: true, signed_off: false }; },
    writeSharedDesign: async (_id: string, _tail: string, body: Record<string, unknown>) => { verdicts.push(body.rev as number); return { ...plan, me: "me" }; }, libraryPeople: async () => ({ people: [] }),
    sharedDesignHistory: history, sharedDesignRevisionChanges: revisionChanges,
  };
  const store = createAppStore();
  const refresh = async () => {
    const before = reads;
    await act(async () => {
      if (reader === "shared") vi.advanceTimersByTime(30_000);
      else store.dispatch({ type: "stream", message: { type: "event", id: reads, ts: reads, kind: "visual.plan_changed", root_id: "boss", repo_root: null, agent_id: "boss", workspace_id: null, task_id: null, payload: { visual: plan.id } } });
    });
    expect(reads).toBe(before + 1);
  };
  render(inTestStore(reader === "author"
    ? <PlanReader client={client} visual={visual} onBack={() => {}} onChanged={() => {}} />
    : <SharedDesignReader client={client} docId={plan.id} onBack={() => {}} />, store));
  await screen.findByText("Latest passage.");
  const verdictButton = () => screen.getByTestId(reader === "author" ? "plan-approve" : "plan-sign-off") as HTMLButtonElement;
  expect(verdictButton().disabled).toBe(false);
  expect(screen.getAllByRole("button")).toContain(verdictButton());
  // A comment begun on the latest stays open in the column while an earlier revision is shown.
  const { box: draftBox } = await commentOn("Latest passage.");
  fireEvent.change(draftBox, { target: { value: "Check this." } });
  fireEvent.click(screen.getByTestId("plan-rev").closest("button")!);
  await act(async () => {});
  const timeline = screen.getByTestId("doc-history");
  expect(timeline.dataset.state).toBe("ready");
  fireEvent.click(within(timeline).getByRole("button"));
  // A background read must preserve the request for an immutable revision.
  await refresh();
  await act(async () => finishComparison(comparison));
  const pane = screen.getByTestId("plan-doc");
  const shown = within(pane).getByRole("region", { name: "Revision comparison" });
  expect(shown.dataset.revision).toBe("2");
  expect(shown.querySelector("del")?.textContent).toBe("Earlier");
  expect(shown.querySelector("ins")?.textContent).toBe("Revised");
  expect(within(pane).queryByText("Latest passage.")).toBeNull();
  expect(within(pane).queryByRole("button", { name: "Edit Summary" })).toBeNull();
  // Zoom scales the comparison too, not just the live text.
  fireEvent.keyDown(pane, { key: "=", metaKey: true });
  const body = within(shown).getByTestId("revision-body");
  expect(body.dataset.zoom).toBe("1.25");
  expect(body.contains(screen.getByTestId("plan-rev"))).toBe(false);
  expect(body.contains(shown.querySelector("[data-section]"))).toBe(true);
  fireEvent.keyDown(pane, { key: "0", metaKey: true });
  expect(body.dataset.zoom).toBe("1");
  // Sent from there, it isn't written over the earlier revision: it stays, and the reader says why.
  await act(async () => fireEvent.submit(screen.getByTestId("thread-draft")));
  expect([verdicts, draftBox.value, screen.queryAllByRole("alert").length > 0]).toEqual([[], "Check this.", true]);
  fireEvent.click(within(screen.getByTestId("thread-draft")).getByRole("button", { name: "Cancel" }));
  await act(async () => fireEvent.click(verdictButton()));
  expect(verdicts).toEqual([]);
  expect(verdictButton().disabled).toBe(true);
  // Nor should another read replace the comparison once it is displayed.
  await refresh();
  expect(within(pane).getByRole("region", { name: "Revision comparison" })).toBe(shown);
  fireEvent.click(screen.getByTestId("plan-rev"));
  expect(within(pane).queryByRole("region", { name: "Revision comparison" })).toBeNull();
  expect(within(pane).getByText("Latest passage.")).toBeTruthy();
  expect(verdictButton().disabled).toBe(false);
  await act(async () => fireEvent.click(verdictButton()));
  expect(verdicts).toEqual([3]);
});

it("keeps an approved plan board live from recorded worker events and drops stale reads", async () => {
  const plan: Plan = atPhase({ id: visual.id, session: "boss", title: visual.title, rev: 1, state: "open", markdown: "## Goal\nPresets", lede: "Presets", sections: [], decisions: [], split: [
    { id: "schema", title: "Schema", test: "pytest schema", task_id: "t_schema", state: "queued", test_state: "not run" },
    { id: "ui", title: "UI", test: "vitest presets", task_id: "t_ui", state: "queued", test_state: "not run" },
    { id: "docs", title: "Docs", state: "queued", test_state: "not run" },
  ], queued: 2, created_at: 1 }, "approved");
  const reads: ((p: Plan) => void)[] = [];
  let decided!: (p: Plan) => void;
  const client: PlansClient & PlanDocClient & VisualsClient = {
    ...visuals, ...docWrites(() => plan),
    plan: () => new Promise<Plan>((resolve) => reads.push(resolve)),
    decidePlan: async () => plan,
    buildPlanVersion: () => new Promise((resolve) => { decided = (p) => resolve(versionReply(p)); }),
  };
  const store = createAppStore();
  const view = render(inTestStore(<><PlanReader client={client} visual={visual} onBack={() => {}} onChanged={() => {}} /></>, store));
  await act(async () => reads.shift()!(plan));
  expect(screen.queryByRole("region", { name: "Plan board" })).toBeNull();
  await act(async () => fireEvent.click(screen.getByTestId("plan-build")));
  const event = (id: number) => act(() => store.dispatch({ type: "stream", message: { type: "event", id, ts: id, kind: "agent.status", root_id: "boss", repo_root: null, agent_id: "a_schema", workspace_id: null, task_id: "t_schema", payload: {} } }));
  event(1);
  await act(async () => reads.shift()!({ ...plan, state: "approved" }));
  const board = () => screen.getByRole("region", { name: "Plan board" });
  expect(within(board()).getAllByText(/queued/).length).toBe(3);
  expect(within(board()).getByTestId("task-schema").querySelector("[data-test-state]")?.getAttribute("data-test-state")).toBe("not run");
  event(2);
  const older = reads.shift()!;
  event(3);
  const approved: Plan = { ...plan, state: "approved", split: plan.split.map((w, i) => ({ ...w, agent_id: i < 2 ? `a_${w.id}` : null, state: i === 0 ? "working" : i === 1 ? "in review" : "queued", test_state: i === 0 ? "failing" : i === 1 ? "passing" : "not run" })) };
  await act(async () => reads.shift()!(approved));
  expect(within(board()).getByTestId("task-schema").textContent).toContain("a_schema");
  expect(within(board()).getByTestId("task-ui").textContent).toContain("in review");
  expect(within(board()).getByTestId("task-schema").querySelector<HTMLElement>("[data-test-state]")?.dataset.testState).toBe("failing");
  expect(screen.getByTestId("plan-board-progress").textContent).toContain("1 of 3 green");
  await act(async () => older({ ...plan, state: "approved" }));
  // The verdict's own reply is older than what the events brought: it changes nothing, and the
  // plan is read once more.
  await act(async () => decided({ ...plan, state: "approved" }));
  expect(screen.getByTestId("plan-board-progress").textContent).toContain("1 of 3 green");
  await act(async () => reads.shift()!({ ...approved, split: approved.split.map((w) => ({ ...w, state: "merged", test_state: "passing" })) }));
  expect(screen.getByTestId("plan-board-progress").textContent).toContain("3 of 3 green");
  expect(within(board()).getByTestId("task-schema").textContent).toContain("merged");
  view.unmount();
});

/* Highlights the first word of a passage and opens a comment on it from the toolbar. */
const commentOn = async (passage: string) => {
  const text = (await screen.findByText(passage)).firstChild!;
  const range = document.createRange();
  range.setStart(text, 0);
  range.setEnd(text, 7);
  window.getSelection()!.removeAllRanges();
  window.getSelection()!.addRange(range);
  fireEvent.mouseUp(screen.getByTestId("plan-doc"));
  const toolbar = screen.getByRole("toolbar");
  fireEvent.click(toolbar.querySelector<HTMLElement>('[data-action="comment"]')!);
  return { toolbar: [...toolbar.querySelectorAll<HTMLElement>("button")].map((b) => b.dataset.action),
    box: within(screen.getByTestId("thread-draft")).getByRole<HTMLTextAreaElement>("textbox") };
};
const mentionRows = () => within(screen.getByTestId("mention-list")).getAllByRole("option");

it("keeps a written comment on its original passage when another passage is selected", async () => {
  const passage = "Workers run on your machine.";
  let plan = doc(1, passage);
  const client: PlansClient & PlanDocClient & VisualsClient = {
    ...visuals, ...docWrites(() => plan), plan: async () => plan, decidePlan: async () => plan,
    commentPlan: async (_id, rev, anchor, text) => (plan = { ...plan, threads: [
      { id: 1, kind: "comment", rev, anchor: { ...anchor, state: "current" }, author: "person", text, status: "open", at: 1 },
    ] }),
  };
  render(<PlanReader client={client} visual={visual} onBack={() => {}} onChanged={() => {}} />);
  const { box } = await commentOn(passage);
  fireEvent.change(box, { target: { value: "Which workers?" } });
  const other = await commentOn("run on your machine.");
  expect(other.box.value).toBe("Which workers?");
  await act(async () => fireEvent.click(screen.getByTestId("plan-send-back")));
  expect(plan.threads?.[0]).toMatchObject({
    text: "Which workers?", anchor: { kind: "text", section: "summary", start: 0, quote: "Workers" },
  });
});

it("drops the selection toolbar when the passage changes before Comment is pressed", async () => {
  const passage = "Workers run on your machine.";
  let plan = doc(1, passage);
  const client = { ...visuals, ...docWrites(() => plan), plan: async () => plan, decidePlan: async () => plan };
  const reader = (v: VisualDTO) => <PlanReader client={client} visual={v} onBack={() => {}} onChanged={() => {}} />;
  const view = render(reader(visual));
  const range = document.createRange();
  range.selectNodeContents(await screen.findByText(passage));
  window.getSelection()!.removeAllRanges();
  window.getSelection()!.addRange(range);
  fireEvent.mouseUp(screen.getByTestId("plan-doc"));
  expect(screen.getByRole("toolbar")).toBeTruthy();
  plan = doc(2, "Use hosted machines.");
  await act(async () => view.rerender(reader({ ...visual, rev: 2 })));
  expect(await screen.findByText("Use hosted machines.")).toBeTruthy();
  expect(screen.queryByRole("toolbar")).toBeNull();
});

it("sends the open comment before sending the plan back", async () => {
  const passage = "Workers run on your machine.";
  let plan = doc(1, passage);
  const delivered: string[] = [];
  let rejectPost = true;
  let rejectVerdict = false;
  const client: PlansClient & PlanDocClient & VisualsClient = {
    ...visuals, ...docWrites(() => plan), plan: async () => plan,
    commentPlan: async (_id, rev, anchor, text) => {
      if (rejectPost) throw new Error("offline");
      plan = { ...plan, threads: [...(plan.threads ?? []),
        { id: 1, kind: "comment", rev, anchor: { ...anchor, state: "current" }, author: "person", text, status: "open", at: 1 },
      ] };
      return plan;
    },
    decidePlan: async () => {
      if (rejectVerdict) throw new Error("offline");
      delivered.push(...(plan.threads ?? []).map(t => t.text));
      return { ...plan, state: "redirected" };
    },
  };
  render(<PlanReader client={client} visual={visual} onBack={() => {}} onChanged={() => {}} />);
  const { box } = await commentOn(passage);
  fireEvent.change(box, { target: { value: "Which workers?" } });
  const sendBack = () => act(async () => { fireEvent.click(screen.getByTestId("plan-send-back")); });
  await sendBack();
  expect(within(screen.getByTestId("thread-draft")).getByRole<HTMLTextAreaElement>("textbox").value).toBe("Which workers?");
  expect(screen.getByTestId("plan-send-back")).toBeTruthy();
  rejectPost = false;
  rejectVerdict = true;
  await sendBack();
  expect(screen.queryByTestId("thread-draft")).toBeNull();
  expect(screen.getByTestId("thread-1")).toBeTruthy();
  rejectVerdict = false;
  await sendBack();
  expect(delivered).toEqual(["Which workers?"]);
});

it("stops Send back when the comment response brings in another revision", async () => {
  const passage = "Workers run on your machine.";
  const plan = doc(1, passage);
  let redirected = false;
  const client = {
    ...visuals, ...docWrites(() => plan), plan: async () => plan,
    commentPlan: async () => doc(2, "The plan changed."),
    decidePlan: async () => { redirected = true; return plan; },
  };
  render(<PlanReader client={client} visual={visual} onBack={() => {}} onChanged={() => {}} />);
  const { box } = await commentOn(passage);
  fireEvent.change(box, { target: { value: "Which workers?" } });
  await act(async () => fireEvent.click(screen.getByTestId("plan-send-back")));
  expect(screen.getByText("The plan changed.")).toBeTruthy();
  expect(redirected).toBe(false);
});

it("asks brindle from a teammate's reply on a shared plan", async () => {
  let plan = { ...doc(1, "Read this", { threads: [{ id: 1, rev: 1, author: "u-alex", author_name: "Alex Kim", at: 1, text: "A note.",
    kind: "comment", status: "open", anchor: { kind: "section", section: "summary", state: "current" },
    replies: [{ id: 2, author: "u-alex", text: "See the diagram.", at: 2, from_supervisor: true }] }] }),
  me: "u-maya", author: "u-alex", can_comment: true, teammate_names: { "u-alex": "Alex Kim" } };
  const written: Record<string, unknown>[] = [];
  const client = { sharedDesign: async () => plan, libraryPeople: async () => ({ people: [] }),
    writeSharedDesign: async (_id: string, _tail: string, body: Record<string, unknown>) => {
      written.push(body);
      const [thread] = plan.threads!;
      plan = { ...plan, threads: [{ ...thread, replies: [...thread.replies!,
        { id: 3, author: "person", text: String(body.text), at: 3, question: body.question === true }] }] };
      return plan;
    } };
  render(<SharedDesignReader client={client} docId={plan.id} onBack={() => {}} />);
  const thread = await screen.findByTestId("thread-1");
  fireEvent.click(within(thread).getByRole("button", { name: "Reply" }));
  const reply = within(thread).getByRole<HTMLInputElement>("textbox", { name: "Reply" });
  fireEvent.change(reply, { target: { value: "@" } });
  expect.soft(mentionRows().some((row) => row.dataset.mention === "brindle")).toBe(true);
  fireEvent.change(reply, { target: { value: "@brindle is this settled?" } });
  await act(async () => fireEvent.submit(reply.closest("form")!));
  expect.soft(written).toEqual([{ rev: 1, parent: 1, text: "@brindle is this settled?", question: true, client_id: expect.any(String) }]);
  expect(screen.getByTestId("thread-1").querySelector('[data-state="supervisor-replying"]')).toBeTruthy();
});

it("sends the Library plan owner's explicit follow-up without inferring a pending answer from an earlier reply", async () => {
  let plan = { ...doc(1, "Read this", { gate: { state: "waiting", required: 1, signed: 0, waiting_on: ["u-bri"],
    reviewers: [{ sub: "u-bri", required: true, status: "waiting" }] },
    threads: [{ id: 1, rev: 1, author: "person", at: 1, text: "A note.",
    kind: "comment", status: "open", anchor: { kind: "section", section: "summary", state: "current" },
    replies: [{ id: 2, author: "person", text: "See the diagram.", at: 2, from_supervisor: true },
      { id: 3, author: "person", text: "I checked the plan.", at: 3 }] }] }),
  me: "u-maya", author: "person", can_comment: true, teammate_names: { "u-bri": "Brindle" } };
  const client = { sharedDesign: async () => plan, libraryPeople: async () => ({ people: [] }),
    writeSharedDesign: async (_id: string, _tail: string, body: Record<string, unknown>) => {
      const [thread] = plan.threads!;
      const id = thread.replies!.at(-1)!.id + 1;
      plan = { ...plan, threads: [{ ...thread, replies: [...thread.replies!,
        { id, author: "person", text: String(body.text), at: id, question: body.question === true }] }] };
      return plan;
    } };
  render(<SharedDesignReader client={client} docId={plan.id} onBack={() => {}} />);
  const thread = await screen.findByTestId("thread-1");
  fireEvent.click(within(thread).getByRole("button", { name: "Reply" }));
  const reply = within(thread).getByRole<HTMLInputElement>("textbox", { name: "Reply" });
  fireEvent.change(reply, { target: { value: "@" } });
  fireEvent.click(mentionRows().find((row) => row.dataset.key === "u-bri")!);
  await act(async () => fireEvent.submit(reply.closest("form")!));
  expect(plan.threads![0].replies!.at(-1)).toMatchObject({ text: "@Brindle", question: false });
  expect(thread.querySelector('[data-state="supervisor-replying"]')).toBeNull();
  await replyWith(thread, "@brindle I can't see this");
  expect(plan.threads![0].replies!.at(-1)?.question).toBe(true);
  expect(screen.getByTestId("thread-1").querySelector('[data-state="supervisor-replying"]')).toBeTruthy();
});

it.each(["summary", "context"])("asks brindle with @ in a %s comment at once, without turning the question into a change request", async (section) => {
  const passage = "Workers run on your machine.";
  let plan = doc(1, passage, { sections: [{ id: section, title: "Where workers run", markdown: passage }] });
  const store = createAppStore();
  const replies: [string, boolean | undefined][] = [];
  const appendReply = (reply: Omit<PlanReplyDTO, "id" | "at">) => {
    const thread = plan.threads![0];
    const previous = thread.replies ?? [];
    const id = (previous.at(-1)?.id ?? thread.id) + 1;
    plan = { ...plan, threads: [{ ...thread, replies: [...previous, { ...reply, id, at: id }] }] };
    return id;
  };
  const receiveReply = async (reply: Omit<PlanReplyDTO, "id" | "at">) => {
    const id = appendReply(reply);
    await act(async () => store.dispatch({ type: "stream", message: { type: "event", id, ts: id, kind: "visual.plan_changed", root_id: "boss", repo_root: null, agent_id: null, workspace_id: null, task_id: null, payload: {} } }));
  };
  const client: PlansClient & PlanDocClient & VisualsClient = {
    ...visuals, ...docWrites(() => plan), plan: async () => plan, decidePlan: async () => plan,
    commentPlan: async (_id, rev, anchor, text, question) => (plan = { ...plan, threads: [
      { id: 1, kind: "comment", rev, anchor: { ...anchor, state: "current" }, author: "person", text,
        question, status: "open", at: 1 },
    ] }),
    replyPlan: async (_id, _thread, text, question) => {
      replies.push([text, question]);
      appendReply({ author: "person", text, question });
      return plan;
    },
  };
  render(inTestStore(<PlanReader client={client} visual={visual} onBack={() => {}} onChanged={() => {}} />, store));
  // The toolbar offers Comment and Suggest edit, no Ask: "@" then Enter picks brindle.
  const { toolbar, box } = await commentOn(passage);
  expect(toolbar).toEqual(["comment", "suggest"]);
  fireEvent.change(box, { target: { value: "@" } });
  expect(mentionRows()[0].dataset.mention).toBe("brindle");
  expect(mentionRows()[0].querySelector("[data-mention-hint]")).toBeTruthy();
  expect(mentionRows()[0].getAttribute("aria-selected")).toBe("true");
  fireEvent.keyDown(box, { key: "Enter" });
  expect(screen.queryByTestId("mention-list")).toBeNull();
  fireEvent.change(box, { target: { value: `${box.value}where?` } });
  await act(async () => fireEvent.submit(screen.getByTestId("thread-draft")));
  const thread = screen.getByTestId("thread-1");
  const seesReplies = () => thread.querySelector('[data-state="brindle-sees-replies"]');
  const sendReply = async (value: string) => {
    fireEvent.click(within(thread).getByRole("button", { name: "Reply" }));
    const reply = within(thread).getByRole<HTMLInputElement>("textbox", { name: "Reply" });
    fireEvent.change(reply, { target: { value } });
    await act(async () => fireEvent.submit(reply.closest("form")!));
  };
  expect(plan.threads![0]).toMatchObject({ text: "@brindle where?", question: true });
  expect(thread.querySelector('[data-mention="brindle"]')).toBeTruthy();
  expect(thread.querySelector('[data-state="supervisor-replying"]')).toBeTruthy();
  expect.soft(seesReplies()).toBeTruthy();
  const failedDelivery = { author: "system", text: "The question could not be delivered." };
  await sendReply("@brindle what about shared machines?");
  const firstQuestionId = plan.threads![0].id;
  const secondQuestionId = plan.threads![0].replies!.at(-1)!.id;
  // The first request's delivery fails after the second is already waiting.
  await receiveReply({ ...failedDelivery, failed_question_id: firstQuestionId });
  expect.soft(seesReplies()).toBeTruthy();
  await receiveReply({ ...failedDelivery, failed_question_id: firstQuestionId });
  expect.soft(seesReplies()).toBeTruthy();
  await receiveReply({ ...failedDelivery, failed_question_id: secondQuestionId });
  expect.soft(seesReplies()).toBeNull();
  await sendReply("I meant local workers.");
  expect.soft(seesReplies()).toBeNull();
  await sendReply("@brindle where do local workers run?");
  expect.soft(seesReplies()).toBeTruthy();
  await receiveReply({ author: "supervisor", text: "On your own machine.", from_supervisor: true });
  expect(thread.querySelector('[data-from-supervisor="true"]')).toBeTruthy();
  expect.soft(thread.querySelector('[data-from-supervisor="true"] [data-author="brindle"] [data-avatar="brindle"]')).toBeTruthy();
  expect(thread.querySelector('[data-state="supervisor-replying"]')).toBeNull();
  // Nothing to send, and the plan can still be sent back.
  expect(screen.getByTestId<HTMLButtonElement>("plan-send-back").disabled).toBe(false);
  expect(screen.queryByTestId("footer-feedback")).toBeNull();
  expect((screen.getByTestId("plan-approve") as HTMLButtonElement).disabled).toBe(false);
  // brindle has spoken here, so the thread says it sees replies; one that asks it again goes as a question.
  expect(seesReplies()).toBeTruthy();
  await sendReply("Does that include workers on a teammate's machine?");
  expect.soft(thread.querySelector('[data-state="supervisor-replying"]')).toBeTruthy();
  await sendReply("And new orgs, @Brindle?");
  expect(replies).toEqual([["@brindle what about shared machines?", true], ["I meant local workers.", false], ["@brindle where do local workers run?", true],
    ["Does that include workers on a teammate's machine?", false], ["And new orgs, @Brindle?", true]]);
  expect(screen.getByTestId("thread-1").querySelector('[data-state="supervisor-replying"]')).toBeTruthy();
  await receiveReply(failedDelivery);
  expect(seesReplies()).toBeTruthy();
});

it("counts a plain reply to send, and not one that asked brindle, which went to it at once", async () => {
  const plan = doc(1, "Read this", { threads: [{ id: 1, rev: 1, author: "teammate:u-maya", at: 1, text: "A note.", kind: "comment",
    status: "open", anchor: { kind: "section", section: "summary", state: "current" }, sent: true, replies: [
      { id: 2, author: "person", text: "Agreed.", at: 2 },
      { id: 3, author: "person", text: "@brindle is this settled?", at: 3, question: true },
    ] }] });
  const client = { ...visuals, ...docWrites(() => plan), plan: async () => plan, decidePlan: async () => plan };
  render(<PlanReader client={client} visual={visual} onBack={() => {}} onChanged={() => {}} />);
  expect((await screen.findByTestId("footer-feedback")).dataset.count).toBe("1");
});

/* A plan with one open thread, its client recording what is sent, and the thread's reply box. */
const replying = async (more: Partial<Plan> = {}) => {
  const plan = doc(1, "Read this", { ...more, threads: [{ id: 1, rev: 1, author: "teammate:u-maya", at: 1, text: "A note.", kind: "comment",
    status: "open", anchor: { kind: "section", section: "summary", state: "current" }, sent: true }] });
  const sent: string[] = [];
  const client = { ...visuals, ...docWrites(() => plan), plan: async () => plan,
    replyPlan: async (_id: string, _thread: number, text: string) => { sent.push(`reply ${text}`); return plan; },
    decidePlan: async () => { sent.push("verdict"); return plan; } };
  render(<PlanReader client={client} visual={visual} onBack={() => {}} onChanged={() => {}} />);
  await screen.findByTestId("plan-send-back");
  fireEvent.click(within(screen.getByTestId("thread-1")).getByRole("button", { name: "Reply" }));
  return { sent, box: within(screen.getByTestId("thread-1")).getByRole("textbox", { name: "Reply" }) };
};
const sendBackNow = () => act(async () => { fireEvent.click(screen.getByTestId("plan-send-back")); });

it("holds the build while a reply is still in its box, unless it asks brindle, and Send back sends it first", async () => {
  const { sent, box } = await replying();

  fireEvent.change(box, { target: { value: "One more thing." } });
  expect(screen.getByTestId("plan-approve").dataset.state).toBe("blocked");
  fireEvent.change(box, { target: { value: "@brindle why?" } });
  expect(screen.getByTestId("plan-approve")).toBeTruthy();
  fireEvent.change(box, { target: { value: "One more thing." } });
  await sendBackNow();
  expect(sent).toEqual(["reply One more thing.", "verdict"]);
  expect(box).toHaveProperty("value", "");
});

it("sends a typed reply on a plan already sent back, where it is all there is to send", async () => {
  const { sent, box } = await replying({ state: "redirected", verdict: { approved: false, at: 13, rev: 1 } });
  fireEvent.change(box, { target: { value: "And this." } });
  await sendBackNow();
  expect(sent).toEqual(["reply And this.", "verdict"]);
});

it("doesn't send a reply cleared while Send back was still sending the one before it", async () => {
  const note = (id: number) => ({ id, rev: 1, author: "teammate:u-maya", at: id, text: `Note ${id}.`, kind: "comment" as const,
    status: "open" as const, anchor: { kind: "section" as const, section: "summary", state: "current" as const }, sent: true });
  const plan = doc(1, "Read this", { threads: [note(1), note(2)] });
  const sent: string[] = [];
  let back!: () => void;
  const client = { ...visuals, ...docWrites(() => plan), plan: async () => plan,
    replyPlan: (_id: string, _thread: number, text: string) => {
      sent.push(`reply ${text}`);
      return new Promise<Plan>((resolve) => { back = () => resolve(plan); });
    },
    decidePlan: async () => { sent.push("verdict"); return plan; } };
  render(<PlanReader client={client} visual={visual} onBack={() => {}} onChanged={() => {}} />);
  await screen.findByTestId("plan-send-back");
  const [, second] = [1, 2].map((id) => {
    const thread = within(screen.getByTestId(`thread-${id}`));
    fireEvent.click(thread.getByRole("button", { name: "Reply" }));
    const box = thread.getByRole("textbox", { name: "Reply" });
    fireEvent.change(box, { target: { value: `Reply ${id}.` } });
    return box;
  });

  await sendBackNow();
  fireEvent.change(second, { target: { value: "" } });
  await act(async () => back());

  expect(sent).toEqual(["reply Reply 1.", "verdict"]);
});

it("starts Send back's new draft on an approved version from what is on screen", async () => {
  const plan = atPhase(doc(1, "Read this"), "approved", 2);
  const started: unknown[] = [];
  const client = { ...visuals, ...docWrites(() => plan), plan: async () => plan, decidePlan: async () => plan,
    startPlanDraft: async (id: string, onScreen?: object) => { started.push([id, onScreen]); return versionReply(plan); } };
  render(<PlanReader client={client} visual={visual} onBack={() => {}} onChanged={() => {}} />);
  await screen.findByTestId("plan-send-back");
  await sendBackNow();
  expect(started).toEqual([[plan.id, { rev: 1, on_screen_version: 2 }]]);
});

it("narrows @ to a person on the plan, and a comment naming them stays between people", async () => {
  const passage = "Workers run on your machine.";
  let plan = doc(1, passage, { gate: { state: "waiting", required: 1, signed: 0, waiting_on: ["u-maya"],
    reviewers: [{ sub: "u-maya", name: "Maya Okafor", required: true, status: "waiting" }] } });
  const client: PlansClient & PlanDocClient & VisualsClient = {
    ...visuals, ...docWrites(() => plan), plan: async () => plan, decidePlan: async () => plan,
    commentPlan: async (_id, rev, anchor, text, question) => (plan = { ...plan, threads: [
      { id: 1, kind: "comment", rev, anchor: { ...anchor, state: "current" }, author: "person", text, question, status: "open", at: 1 },
    ] }),
  };
  render(<PlanReader client={client} visual={visual} onBack={() => {}} onChanged={() => {}} />);
  const { box } = await commentOn(passage);
  // Picked with the caret inside a word, the whole word is replaced and what follows it stays.
  fireEvent.change(box, { target: { value: "@brindle, thanks" } });
  box.setSelectionRange(4, 4);
  fireEvent.keyUp(box);
  fireEvent.keyDown(box, { key: "Enter" });
  expect(box.value).toBe("@brindle, thanks");
  fireEvent.change(box, { target: { value: "@" } });
  expect(mentionRows().map((row) => row.dataset.key)).toEqual(["brindle", "u-maya"]);
  fireEvent.change(box, { target: { value: "@sup" } });
  expect(screen.queryByTestId("mention-list")).toBeNull();
  fireEvent.change(box, { target: { value: "@ma" } });
  expect(mentionRows().map((row) => row.dataset.key)).toEqual(["u-maya"]);
  fireEvent.keyDown(box, { key: "Enter" });
  fireEvent.change(box, { target: { value: `${box.value}can you check with @Supervisor?` } });
  await act(async () => fireEvent.submit(screen.getByTestId("thread-draft")));
  expect(plan.threads![0]).toMatchObject({ text: "@Maya Okafor can you check with @Supervisor?", question: false });
  expect(screen.getByTestId("thread-1").querySelector('[data-mention="person"]')).toBeTruthy();
  expect(screen.getByTestId("thread-1").querySelector('[data-mention="brindle"]')).toBeNull();
});

it("posts an ordinary comment when the picker names a teammate called Brindle", async () => {
  const passage = "Workers run on your machine.";
  let plan = doc(1, passage, { gate: { state: "waiting", required: 1, signed: 0, waiting_on: ["u-reviewer"],
    reviewers: [{ sub: "u-reviewer", name: "Brindle", required: true, status: "waiting" }] } });
  const client: PlansClient & PlanDocClient & VisualsClient = {
    ...visuals, ...docWrites(() => plan), plan: async () => plan, decidePlan: async () => plan,
    commentPlan: async (_id, rev, anchor, text, question) => (plan = { ...plan, threads: [
      { id: 1, kind: "comment", rev, anchor: { ...anchor, state: "current" }, author: "person", text, question, status: "open", at: 1 },
    ] }),
  };
  render(<PlanReader client={client} visual={visual} onBack={() => {}} onChanged={() => {}} />);
  const { box } = await commentOn(passage);
  fireEvent.change(box, { target: { value: "@bri" } });
  fireEvent.click(mentionRows().find((row) => row.dataset.key === "u-reviewer")!);
  fireEvent.change(box, { target: { value: `${box.value}can you check this?` } });
  fireEvent.change(box, { target: { value: `  ${box.value}`, selectionStart: 2, selectionEnd: 2 } });
  await act(async () => fireEvent.submit(screen.getByTestId("thread-draft")));
  expect(plan.threads![0]).toMatchObject({ text: "@Brindle can you check this?", question: false });
});

const sharedNote = (id: number) => ({ id, rev: 1, author: "u-alex", author_name: "Alex Kim", at: id, text: `Note ${id}.`,
  kind: "comment" as const, status: "open" as const, anchor: { kind: "section" as const, section: "summary", state: "current" as const } });
const replyWith = async (thread: HTMLElement, text: string) => {
  fireEvent.click(within(thread).getByRole("button", { name: "Reply" }));
  const box = within(thread).getByRole<HTMLInputElement>("textbox", { name: "Reply" });
  fireEvent.change(box, { target: { value: text } });
  await act(async () => fireEvent.submit(box.closest("form")!));
  return box;
};

it("sends replies queued behind another write once it is back, but not one whose thread that write closed", async () => {
  let plan = { ...doc(1, "Read this", { threads: [sharedNote(1), sharedNote(2), sharedNote(3)] }), me: "u-maya", author: "u-alex", can_comment: true, can_suggest: true, can_sign_off: true };
  const written: unknown[] = [];
  const back: (() => void)[] = [];
  const client = { sharedDesign: async () => plan, libraryPeople: async () => ({ people: [] }),
    writeSharedDesign: (_id: string, _tail: string, body: Record<string, unknown>) => {
      written.push(body.text);
      return new Promise<typeof plan>((resolve) => back.push(() => resolve(plan)));
    } };
  render(<SharedDesignReader client={client} docId={plan.id} onBack={() => {}} />);
  await replyWith(await screen.findByTestId("thread-1"), "First.");
  await replyWith(screen.getByTestId("thread-2"), "Second.");
  await replyWith(screen.getByTestId("thread-3"), "Third.");
  expect(written).toEqual(["First."]);
  // Someone resolved the second reply's thread meanwhile, and took away suggesting and signing off:
  // the third still goes, as comments are still allowed, and the second's refusal stays on screen.
  plan = { ...plan, can_suggest: false, can_sign_off: false, threads: plan.threads!.map((t) => t.id === 2 ? { ...t, status: "resolved" as const } : t) };
  while (back.length) await act(async () => back.shift()!());
  expect(written).toEqual(["First.", "Third."]);
  expect(screen.getAllByRole("alert").length).toBeGreaterThan(0);
  // The replies kept are saved for the plan: none may open in the next test's threads.
  for (const id of [1, 2, 3]) savePlanDraft({ app: null, doc: JSON.stringify([plan.id, "u-maya"]) }, `reply:${id}`, null);
});

it("keeps a comment and says so when its receipt is for another account", async () => {
  const passage = "Workers run on your machine.";
  const plan = { ...doc(1, passage), me: "u-maya", author: "u-alex", can_comment: true };
  const client = { sharedDesign: async () => plan, libraryPeople: async () => ({ people: [] }),
    // The sign-in changed while it was out: the daemon queued it for that account.
    writeSharedDesign: async () => ({ id: plan.id, me: "u-other", outbox: [] }) as unknown as typeof plan };
  render(<SharedDesignReader client={client} docId={plan.id} onBack={() => {}} />);
  const { box } = await commentOn(passage);
  fireEvent.change(box, { target: { value: "Please check." } });
  await act(async () => fireEvent.submit(screen.getByTestId("thread-draft")));
  expect(screen.getByTestId("thread-draft")).toBeTruthy();
  expect(box.value).toBe("Please check.");
  expect(screen.getAllByRole("alert").length).toBeGreaterThan(0);
  fireEvent.click(within(screen.getByTestId("thread-draft")).getByRole("button", { name: "Cancel" }));
});

it("tags a reviewer on a shared plan by name, never their email, and sends the comment", async () => {
  const passage = "Workers run on your machine.";
  const sam = "sam.lee@gmail.com";
  const bri = "brindle@gmail.com";
  // The Library knows Sam only by their email: its directory falls back to it as the name. Bri's
  // and Kim's directory rows say only their email too, but the review knows Bri's name and the
  // plan saved Kim's.
  const plan = { ...doc(1, passage, { gate: { state: "waiting", required: 3, signed: 0, waiting_on: [sam, bri, "u-kim"],
    reviewers: [{ sub: sam, name: null, required: true, status: "waiting" }, { sub: bri, name: "Brianna Lee", required: true, status: "waiting" },
      { sub: "u-kim", name: null, required: true, status: "waiting" }] },
  // Notes an earlier picker wrote with the email still name them, brindle@… included.
  threads: [{ id: 1, rev: 1, author: "u-alex", author_name: "Alex Kim", at: 1, text: "@sam.lee@gmail.com and @brindle@gmail.com, thoughts?",
    kind: "comment" as const, status: "open" as const, anchor: { kind: "section" as const, section: "summary", state: "current" as const } }] }),
  me: "u-maya", author: "u-alex", can_comment: true, teammate_names: { "u-alex": "Alex Kim", [sam]: sam, [bri]: bri, "u-kim": "Kim Park" } };
  const written: Record<string, unknown>[] = [];
  const client = { sharedDesign: async () => plan, libraryPeople: async () => ({ people: [{ sub: bri, email: bri, display_name: bri },
    { sub: "u-kim", email: "kim.p@gmail.com", display_name: "kim.p@gmail.com" }] }),
    writeSharedDesign: async (_id: string, _tail: string, body: Record<string, unknown>) => { written.push(body); return plan; } };
  render(<SharedDesignReader client={client} docId={plan.id} onBack={() => {}} />);
  const thread = await screen.findByTestId("thread-1");
  await waitFor(() => expect(thread.textContent).toContain("@Brianna Lee"));
  expect([...thread.querySelectorAll<HTMLElement>("[data-mention]")].map((m) => [m.textContent, m.dataset.mention, m.dataset.key]))
    .toEqual([["@Sam Lee", "person", sam], ["@Brianna Lee", "person", bri]]);
  expect(thread.textContent).toContain("@Brianna Lee, thoughts?");
  const { box } = await commentOn(passage);
  fireEvent.change(box, { target: { value: "@" } });
  const offered = mentionRows().map((row) => row.textContent).join(" ");
  expect([offered.includes("Sam Lee"), offered.includes("Brianna Lee"), offered.includes("Kim Park"), offered.includes("@")]).toEqual([true, true, true, false]);
  fireEvent.change(box, { target: { value: "@sa" } });
  expect(mentionRows().map((row) => row.dataset.key)).toEqual([sam]);
  expect(mentionRows()[0].textContent).not.toContain("@");
  fireEvent.keyDown(box, { key: "Enter" });
  expect(box.value).toBe("@Sam Lee ");
  fireEvent.change(box, { target: { value: `${box.value}can you check this?` } });
  await act(async () => fireEvent.keyDown(box, { key: "Enter", metaKey: true }));
  expect(written).toEqual([expect.objectContaining({ text: "@Sam Lee can you check this?" })]);
  expect(written[0]).not.toHaveProperty("question");
});

it("design doc reader", async () => {
  // An emoji leads each section: the engine's offsets count it as one character, the screen as two.
  const summary = "🚀 Workers run on a **machine** the customer controls.";
  const voter = "64680428-2b70-4a42-839b-1b1e05b51ca4";
  let plan: Plan = atPhase({ id: visual.id, session: "boss", title: "Cloud workers", rev: 1, state: "open", markdown: "…", lede: "", queued: 0, created_at: 1, split: [], reference: "DES-0042",
    teammate_names: { [voter]: "David Chen" },
    sections: [{ id: "summary", title: "Summary", markdown: summary }, { id: "api", title: "API sketch", markdown: 'POST 🚀 with a "token" in the body.' }],
    decisions: [{ id: "where", title: "Where cloud workers run", votes: { own: [`teammate:${voter}`, "teammate:unknown"] }, options: [{ id: "own", label: "A · Your own server" }, { id: "hosted", label: "B · PawDelta-hosted" }] }],
    threads: [{ id: 1, kind: "suggestion", rev: 1, author: "supervisor", text: "Tokens end up in logs.", status: "open", at: 1, before: '"token"', after: '"lease"',
      anchor: { kind: "text", section: "api", start: 14, end: 21, quote: '"token"', state: "current" } }], needs_approvers: true }, "draft");
  const calls: unknown[][] = [];
  const client: PlansClient & PlanDocClient & VisualsClient = {
    ...visuals, ...docWrites(() => plan),
    plan: async () => plan, decidePlan: async (_id, verdict) => { calls.push(["verdict", verdict]); return plan; },
    approvePlanVersion: async (_id, version) => { calls.push(["approve", version]); return versionReply(plan); },
    commentPlan: async (_id, rev, anchor, text) => {
      calls.push(["comment", rev, anchor, text]);
      const end = anchor.kind === "text" ? anchor.start + anchor.quote.length : undefined;
      return (plan = { ...plan, threads: [...plan.threads!, { id: 2, kind: "comment", rev, author: "person", text, status: "open", at: 2, anchor: { ...anchor, end, state: "current" } }] });
    },
    acceptPlanSuggestion: async (_id, thread, rev) => {
      calls.push(["accept", thread, rev]);
      return (plan = { ...plan, rev: rev + 1, sections: plan.sections.map((s) => (s.id === "api" ? { ...s, markdown: s.markdown.replace('"token"', '"lease"') } : s)),
        threads: plan.threads!.map((t) => (t.id === thread ? { ...t, status: "accepted" } : t)) });
    },
    editPlan: async (_id, rev, change) => {
      calls.push(["edit", rev, change]);
      return (plan = { ...plan, rev: rev + 1, sections: plan.sections.map((s) => (s.id === change.section ? { ...s, markdown: s.markdown.replace(change.before, change.after) } : s)) });
    },
    confirmPlan: async (_id, rev, decision, option) => {
      calls.push(["confirm", rev, decision, option]);
      return (plan = { ...plan, decisions: plan.decisions.map((d) => ({ ...d, confirmed: option, votes: { [option]: ["person"] } })) });
    },
  };
  const open = () => render(<PlanReader client={client} visual={visual} onBack={() => {}} onChanged={() => {}} />);
  const view = open();
  // One scrolling doc: every section and the decision are on the page at once.
  const doc = await screen.findByTestId("plan-doc");
  // Its reference sits beside the title.
  expect(within(screen.getByRole("heading", { level: 1 })).getByTestId("doc-reference").textContent).toBe("DES-0042");
  const api = within(doc).getByRole("region", { name: "API sketch" });
  const decision = within(doc).getByRole("region", { name: /Where cloud workers run/ });
  expect(within(doc).getByRole("region", { name: "Summary" })).toBeTruthy();

  // A comment on a highlighted range: the highlight runs into bold text, and the comment is
  // anchored on that range of the section's own markdown.
  const range = document.createRange();
  range.setStart(within(doc).getByText(/Workers run on a/).firstChild!, 3);
  range.setEnd(within(doc).getByText("machine").firstChild!, 7);
  window.getSelection()!.removeAllRanges();
  window.getSelection()!.addRange(range);
  fireEvent.mouseUp(doc);
  fireEvent.click(within(screen.getByRole("toolbar")).getByRole("button", { name: "Comment" }));
  const draft = screen.getByTestId("thread-draft");
  fireEvent.change(within(draft).getByRole("textbox"), { target: { value: "Does this include a rented VM?" } });
  await act(async () => fireEvent.click(within(draft).getByRole("button", { name: "Comment" })));
  expect(calls.pop()).toEqual(["comment", 1, { kind: "text", section: "summary", start: 2, quote: "Workers run on a **machine" }, "Does this include a rented VM?"]);
  expect(screen.queryByTestId("thread-draft")).toBeNull();
  expect(screen.getByTestId("thread-2").getAttribute("data-kind")).toBe("comment");
  expect(doc.querySelectorAll('[data-thread="2"]').length).toBe(2);
  expect(doc.querySelector('[data-thread="2"]')?.closest("p")?.nextElementSibling?.contains(screen.getByTestId("thread-2"))).toBe(true);

  // A suggestion shows its before and after, on its card and in the text; accepted, the text
  // is the new revision's and the card moves under Resolved.
  expect(within(screen.getByTestId("thread-1")).getByTestId("suggestion-change").querySelectorAll("del, ins").length).toBe(2);
  expect(api.querySelector("del")?.textContent).toBe('"token"');
  expect(api.querySelector("ins")?.textContent).toBe('"lease"');
  await act(async () => fireEvent.click(within(screen.getByTestId("thread-1")).getByRole("button", { name: "Accept" })));
  expect(calls.pop()).toEqual(["accept", 1, 1]);
  expect(api.querySelector("del, ins")).toBeNull();
  expect(api.textContent).toContain('"lease"');
  expect(within(screen.getByTestId("plan-resolved")).getByTestId("thread-1").getAttribute("data-status")).toBe("accepted");

  // Editing: a section's text opens in its box, and saving sends only what changed, as a direct edit.
  fireEvent.click(screen.getByRole("radio", { name: "Editing" }));
  fireEvent.click(screen.getByRole("button", { name: "Edit Summary" }));
  // Italic's key writes into the box, as its button does.
  const summaryBox = screen.getByLabelText<HTMLTextAreaElement>("Text of Summary");
  summaryBox.setSelectionRange(0, summary.length);
  fireEvent.keyDown(summaryBox, { key: "i", ctrlKey: true });
  expect(summaryBox.value).toBe(`*${summary}*`);
  fireEvent.change(summaryBox, { target: { value: summary.replace("customer", "team") } });
  await act(async () => fireEvent.click(screen.getByRole("button", { name: "Save" })));
  expect(calls.pop()).toEqual(["edit", 2, { section: "summary", start: 35, before: "customer", after: "team" }]);
  expect(screen.queryByLabelText("Text of Summary")).toBeNull();

  // The column collapses to a strip that keeps both counts; the choice outlives the reader.
  fireEvent.click(screen.getByTestId("plan-review-collapse"));
  expect(screen.queryByTestId("plan-review")).toBeNull();
  // Asked for approval (elsewhere), the comment sent: reopened, the version is out, its text frozen.
  plan = atPhase({ ...plan, threads: plan.threads!.map((t) => ({ ...t, sent: true })) }, "asking");
  view.unmount();
  open();
  const strip = await screen.findByTestId("plan-review-strip");
  expect(strip.querySelector('[data-count="comments"]')?.textContent).toBe("1");
  expect(strip.querySelector('[data-count="decisions"]')?.textContent).toBe("1");
  fireEvent.click(strip);
  expect(screen.queryByTestId("plan-review-strip")).toBeNull();
  expect(localStorage.getItem(REVIEW_COLLAPSED_KEY)).toBe("0");

  // Nothing is picked until the person picks one.
  const section = () => within(screen.getByTestId("plan-doc")).getByRole("region", { name: /Where cloud workers run/ });
  expect(within(section()).getByTitle("David Chen").textContent).toBe("DC");
  expect(within(section()).getByTitle("A teammate").textContent).toBe("AT");
  expect(section().innerHTML).not.toContain(voter);
  expect(decision.getAttribute("data-next")).toBe("true");
  const approve = () => within(screen.getByTestId("plan-verdict")).getByTestId("plan-approve") as HTMLButtonElement;
  expect(approve().dataset.state).toBe("pick");
  expect(section().getAttribute("data-state")).toBe("undecided");
  fireEvent.click(screen.getByRole("tab", { name: /Decisions/ }));
  expect(within(screen.getByTestId("plan-todo")).getByRole("button").getAttribute("data-state")).toBe("current");
  await act(async () => fireEvent.click(within(section()).getByRole("radio", { name: "B · PawDelta-hosted" })));
  expect(calls.pop()).toEqual(["confirm", 3, "where", "hosted"]);
  expect(approve().dataset.state).toBe("ready");
  expect(section().getAttribute("data-state")).toBeNull();
  // The picks went with each press; Approve approves the version out for approval, and only that.
  await act(async () => fireEvent.click(approve()));
  expect(calls.pop()).toEqual(["approve", 1]);
});

/* A plan whose latest version is out for approval (phase asking), unless `more` says otherwise.
   Others must approve it, so Approve and Build stay their own presses (PlanSolo.test.tsx). */
const doc = (rev: number, text: string, more: Partial<Plan> = {}): Plan => {
  const plan: Plan = { id: visual.id, session: "boss", title: "Cloud workers", rev, state: "open", markdown: "…", lede: "", queued: 0, created_at: 1, split: [],
    sections: [{ id: "summary", title: "Summary", markdown: text }], decisions: [], threads: [], needs_approvers: true, ...more };
  return more.phase ? plan : atPhase(plan, "asking");
};

it("shows resolved comments from an ordinary heading in its margin or in the Markdown review rail", async () => {
  let plan = doc(1, "Workers run on your machine.", { threads: [
    { id: 1, kind: "comment", rev: 1, author: "person", text: "Check retention.", at: 1, status: "resolved",
      anchor: { kind: "text", section: "summary", quote: "your machine", state: "current" } },
  ] });
  const client = {
    ...visuals, ...docWrites(() => plan), plan: async () => plan, decidePlan: async () => plan,
    resolvePlanThread: async (_id: string, thread: number, resolved: boolean) => {
      plan = { ...plan, threads: plan.threads!.map((t) => t.id === thread ? { ...t, status: resolved ? "resolved" : "open" } : t) };
      return plan;
    },
  };
  render(<PlanReader client={client} visual={visual} onBack={() => {}} onChanged={() => {}} />);
  const margin = await screen.findByTestId("plan-margin");
  const group = within(margin).getByRole("button", { expanded: false });
  expect(group.closest("aside")?.dataset.anchor).toBe('[id="plan-title-summary"]');
  expect(screen.queryByTestId("thread-1")).toBeNull();
  fireEvent.click(group);
  expect(within(margin).getByRole("note").dataset.status).toBe("resolved");
  expect(screen.queryByTestId("plan-resolved")).toBeNull();

  fireEvent.click(screen.getByTestId("doc-markdown-switch"));
  expect(screen.queryByTestId("plan-margin")).toBeNull();
  const review = within(screen.getByTestId("plan-review"));
  const thread = within(review.getByTestId("plan-resolved")).getByTestId("thread-1");
  expect(thread.dataset.status).toBe("resolved");
  fireEvent.click(within(thread).getByRole("button", { name: "Reopen" }));
  await waitFor(() => expect(review.getByTestId("thread-1").dataset.status).toBe("open"));
  expect(review.queryByTestId("plan-resolved")).toBeNull();
});

const unsharedClient = (plan: Plan) => ({
  ...visuals, ...docWrites(() => plan), plan: async () => plan, decidePlan: async () => plan,
  sharePlan: async () => plan, setPlanReviewers: async () => plan, syncPlan: async () => plan,
  signOffPlan: async () => plan, overridePlanPolicy: async () => plan, libraryPeople: async () => ({ people: [] }),
  planPeople: async () => ({ people: [] }), planAccess: async () => ({ shared: false, kept_here: true, scopes: [], people: [] }),
  invitePlanPerson: async () => plan, setPlanPersonAccess: async () => plan, setPlanPersonSignOff: async () => plan,
  removePlanPerson: async () => plan, removePlanScope: async () => plan,
});

it("marks a never-shared plan shipped, and moves it back", async () => {
  const building = atPhase(doc(1, "Workers run on your machine.", { state: "approved" }), "building");
  let current = building;
  const shipPlan = async (id: string, to: string, version?: number | null) => {
    if (to === "shipped" && version !== building.version?.version) throw new Error("not the version shown");
    if (id === building.id) current = atPhase(building, to === "shipped" ? "shipped" : "building");
    return {};
  };
  const client = { ...unsharedClient(building), plan: async () => current, shipPlan };
  render(<PlanReader client={client} visual={visual} onBack={() => {}} onChanged={() => {}} />);

  fireEvent.click(await screen.findByTestId("plan-mark-shipped"));
  fireEvent.click(await screen.findByTestId("plan-move-back"));

  await screen.findByTestId("plan-mark-shipped");
});

it.each([
  doc(1, "Workers run on your machine.", { state: "redirected", verdict: { approved: false, at: 13, rev: 1 } }),
  doc(0, "", { state: "writing", sections: [] }),
])("a $state plan can be cancelled from the reader, and the same reader then shows it closed", async (initial) => {
  const cancelled: Plan = { ...initial, state: "cancelled" };
  // The engine's answer to the cancel is what the reader reads from then on.
  let current: Plan = initial;
  const client: PlansClient & PlanDocClient & VisualsClient & Pick<DaemonClient, "cancelPlan"> = {
    ...visuals, ...docWrites(() => current),
    plan: async () => current, decidePlan: async () => initial,
    cancelPlan: async (_id, rev) => {
      if (rev !== current.rev) throw new Error("Stale plan revision");
      current = cancelled;
      return current;
    },
  };
  render(<PlanReader client={client} visual={visual} onBack={() => {}} onChanged={() => {}} />);
  expect((await screen.findByTestId("plan-decided")).dataset.state).toBe(initial.state);
  expect(screen.getByTestId("plan-verdict").querySelector("[data-testid=plan-build], [data-testid=plan-approve]")).toBeNull();
  expect(screen.queryByTestId("plan-closed")).toBeNull();
  fireEvent.click(screen.getByRole("button", { name: "More" }));
  fireEvent.click(within(screen.getByTestId("plan-more-menu")).getByRole("button", { name: "Cancel planning" }));
  fireEvent.click(screen.getByTestId("plan-cancel"));
  // Same mounted reader: the closed presentation appears from the cancel's answer.
  await screen.findByTestId("plan-closed");
  expect(screen.queryByTestId("plan-cancel")).toBeNull();
  // The status is rendered in its closed presentation, not the changes-requested one.
  expect(screen.getByTestId("plan-status").dataset.presentation).toBe("closed");
});

it("an open plan omits outside work even when the plan response includes it", async () => {
  const current = doc(1, "Workers run on your machine.", {
    alongside: [{ task_id: "t1", title: "Bump the release version", reason: "Fix the release build", state: "queued", can_stop: true }],
  });
  const client: PlansClient & PlanDocClient & VisualsClient = {
    ...visuals, ...docWrites(() => current),
    plan: async () => current, decidePlan: async () => current,
  };
  render(<PlanReader client={client} visual={visual} onBack={() => {}} onChanged={() => {}} />);
  await screen.findByText("Workers run on your machine.");
  expect(screen.queryByTestId("plan-alongside")).toBeNull();
});

it("design doc writes go one at a time, a read sent before one came back can't undo it, and a reply is feedback to send", async () => {
  const base = doc(1, "Workers run on your machine.", {
    decisions: [{ id: "where", title: "Where", mine: "own", options: [{ id: "own", label: "A · Own" }, { id: "hosted", label: "B · Hosted" }] }],
    revisions: [{ rev: 1, author: "supervisor", source: "proposal", at: 10 }],
    threads: [{ id: 1, kind: "comment", rev: 1, author: "teammate:u-maya", text: "Is a rented VM fine?", status: "open", at: 11, anchor: { kind: "section", section: "summary", state: "current" } }] });
  const replied: Plan = { ...base, threads: [{ ...base.threads![0], replies: [{ id: 2, author: "person", text: "Yes, rented too.", at: 12 }] }] };
  const reads: ((p: Plan) => void)[] = [];
  let reply!: (p: Plan) => void;
  const sent: boolean[] = [];
  // The engine marks a reply `sent` once a verdict has carried it.
  const delivered = (p: Plan): Plan => ({ ...p, threads: p.threads!.map((t) => ({ ...t, replies: t.replies?.map((r) => ({ ...r, sent: true })) })) });
  const redirected: Plan = { ...delivered(replied), state: "redirected", verdict: { approved: false, at: 13, rev: 1 } };
  let decided!: (p: Plan) => void;
  const client: PlansClient & PlanDocClient & VisualsClient = {
    ...visuals, ...docWrites(() => replied),
    plan: () => new Promise<Plan>((resolve) => reads.push(resolve)),
    // The first verdict is answered at once; the second, when the test says so.
    decidePlan: (_id, verdict) => (sent.push(verdict.approved) === 1 ? Promise.resolve(redirected) : new Promise<Plan>((resolve) => { decided = resolve; })),
    replyPlan: () => new Promise<Plan>((resolve) => { reply = resolve; }),
  };
  const reader = (v: VisualDTO) => <PlanReader client={client} visual={v} onBack={() => {}} onChanged={() => {}} />;
  const view = render(reader(visual));
  await act(async () => reads[0]({ ...base, threads: [...base.threads!, {
    ...replied.threads![0], id: 4, status: "resolved",
  }] }));
  const bar = () => within(screen.getByTestId("plan-verdict"));
  expect(bar().queryByTestId("footer-feedback")).toBeNull();
  // A read goes out (the session's row changed), then the person's reply.
  view.rerender(reader({ ...visual, answer: { option: "x", note: "", at: 5 } }));
  fireEvent.click(within(screen.getByTestId("thread-1")).getByRole("button", { name: "Reply" }));
  fireEvent.change(within(screen.getByTestId("thread-1")).getByRole("textbox"), { target: { value: "Yes, rented too." } });
  fireEvent.click(within(screen.getByTestId("thread-1")).getByRole("button", { name: "Send" }));
  // A pick is a write too: while the reply is in flight the decision takes none.
  const hosted = within(screen.getByRole("radiogroup", { name: "Where" })).getByRole("radio", { name: "B · Hosted" });
  fireEvent.click(hosted);
  expect([hosted.getAttribute("aria-disabled"), hosted.getAttribute("aria-checked")]).toEqual(["true", "false"]);
  expect((bar().getByTestId("plan-approve") as HTMLButtonElement).disabled).toBe(true);
  await act(async () => reply(replied));
  // The read sent before the reply came back lands after it, without the reply: it is dropped.
  await act(async () => reads[1](base));
  expect(screen.getByTestId("thread-1").textContent).toContain("Yes, rented too.");
  const supervisorReplying = () => screen.getByTestId("thread-1").querySelector('[data-state="supervisor-replying"]');
  expect(supervisorReplying()).toBeNull();
  // The reply alone is something to send back to the supervisor.
  expect(bar().getByTestId("footer-feedback").dataset.count).toBe("1");
  await act(async () => fireEvent.click(bar().getByTestId("plan-send-back")));
  expect(sent).toEqual([false]);
  expect(supervisorReplying()).toBeTruthy();
  // That verdict delivered the reply. One more, written while the supervisor revises, is not
  // delivered by the revision that follows: after the reader is closed and opened again on
  // revision 2, it is still feedback to send.
  const again = [...redirected.threads![0].replies!, { id: 3, author: "person", text: "And spot instances.", at: 14 }];
  fireEvent.click(within(screen.getByTestId("thread-1")).getByRole("button", { name: "Reply" }));
  fireEvent.change(within(screen.getByTestId("thread-1")).getByRole("textbox"), { target: { value: "And spot instances." } });
  fireEvent.click(within(screen.getByTestId("thread-1")).getByRole("button", { name: "Send" }));
  await act(async () => reply({ ...redirected, threads: [{ ...redirected.threads![0], replies: again }] }));
  expect(supervisorReplying()).toBeNull();
  view.unmount();
  const second: Plan = { ...base, rev: 2, revisions: [...base.revisions!, { rev: 2, author: "supervisor", source: "proposal", at: 20 }], threads: [{ ...base.threads![0], replies: again }] };
  const reopened = render(reader({ ...visual, rev: 2 }));
  await act(async () => reads[reads.length - 1]({ ...second, threads: redirected.threads }));
  expect(supervisorReplying()).toBeNull();
  reopened.rerender(reader({ ...visual, rev: 2, answer: { option: "x", note: "", at: 20 } }));
  await act(async () => reads[reads.length - 1](second));
  await act(async () => fireEvent.click(bar().getByTestId("plan-send-back")));
  expect(sent).toEqual([false, false]);
  // The reader is closed before that verdict's answer arrives. The verdict still delivered the
  // reply, which the engine now reports as sent: opened again on revision 3, nothing is left to send.
  reopened.unmount();
  await act(async () => decided({ ...delivered(second), state: "redirected", verdict: { approved: false, at: 21, rev: 2 } }));
  const third = render(reader({ ...visual, rev: 3 }));
  const revised: Plan = { ...delivered(second), rev: 3, revisions: [...second.revisions!, { rev: 3, author: "supervisor" as const, source: "proposal", at: 30 }] };
  await act(async () => reads[reads.length - 1](revised));
  expect(bar().queryByTestId("footer-feedback")).toBeNull();
  // Another device wrote a reply this one never saw, older than the supervisor's latest revision:
  // still feedback to send here, until a delivery from elsewhere marks it sent.
  third.unmount();
  const elsewhere = (sent: boolean): Plan => ({ ...revised, threads: [{ ...revised.threads![0], replies: [{ id: 9, author: "person", text: "From my laptop.", at: 5, sent }] }] });
  const fresh = render(reader({ ...visual, rev: 3 }));
  await act(async () => reads[reads.length - 1](elsewhere(false)));
  expect(bar().getByTestId("footer-feedback").dataset.count).toBe("1");
  fresh.rerender(reader({ ...visual, rev: 3, answer: { option: "x", note: "", at: 6 } }));
  await act(async () => reads[reads.length - 1](elsewhere(true)));
  expect(bar().queryByTestId("footer-feedback")).toBeNull();
});

it("a design doc Send back the engine refuses shows the refusal, stops counting the reply it was delivered elsewhere, and keeps a newer one", async () => {
  const at = (replies: { id: number; at: number; sent: boolean }[]): Plan => doc(2, "Workers run on your machine.", {
    revisions: [{ rev: 1, author: "supervisor", source: "proposal", at: 10 }],
    threads: [{ id: 1, kind: "comment", rev: 1, author: "supervisor", text: "Is a rented VM fine?", status: "open", at: 11, anchor: { kind: "section", section: "summary", state: "current" },
      replies: replies.map((r) => ({ ...r, author: "person", text: `reply ${r.id}` })) }] });
  // This device sees reply 2 as unsent; a verdict from another window had already delivered it.
  let plan = at([{ id: 2, at: 12, sent: false }]);
  const client: PlansClient & PlanDocClient & VisualsClient = {
    ...visuals, ...docWrites(() => plan), plan: async () => plan,
    decidePlan: async () => {
      plan = at([{ id: 2, at: 12, sent: true }]);
      throw new DaemonError("decided", "this revision is already decided", 409);
    },
    replyPlan: async () => (plan = at([{ id: 2, at: 12, sent: true }, { id: 3, at: 25, sent: false }])),
  };
  render(<PlanReader client={client} visual={{ ...visual, rev: 2 }} onBack={() => {}} onChanged={() => {}} />);
  expect((await screen.findByTestId("footer-feedback")).dataset.count).toBe("1");
  await act(async () => fireEvent.click(screen.getByTestId("plan-send-back")));
  // The refusal is shown, and the read that follows reports reply 2 delivered: nothing left to send.
  expect(screen.getByRole("alert")).toBeTruthy();
  expect(screen.queryByTestId("footer-feedback")).toBeNull();
  // A reply written after that is still feedback to send.
  fireEvent.click(within(await screen.findByTestId("thread-1")).getByRole("button", { name: "Reply" }));
  fireEvent.change(within(screen.getByTestId("thread-1")).getByRole("textbox"), { target: { value: "reply 3" } });
  await act(async () => fireEvent.click(within(screen.getByTestId("thread-1")).getByRole("button", { name: "Send" })));
  expect(screen.getByTestId("footer-feedback").dataset.count).toBe("1");
});

it("review_line_no_wrap keeps the completed gate summary on one line", async () => {
  const plan = doc(1, "Read this", {
    sections: [{ id: "context", title: "Context", markdown: "Read this" }],
    gate: { state: "ready", required: 1, signed: 1, waiting_on: [] },
  });
  const client = { ...visuals, ...docWrites(() => plan), plan: async () => plan, decidePlan: async () => plan };
  render(<PlanReader client={client} visual={visual} onBack={() => {}} onChanged={() => {}} />);

  const summary = await screen.findByTestId("approvals-summary");
  const line = summary.querySelector("[data-waiting='0'] > b")!;
  expect(line.classList.contains("truncate")).toBe(true);
});

it("a design doc's build button follows the gate: reviewers listed, disabled with the reason, enabled when ready", async () => {
  const row = (sub: string, status: "signed_off" | "waiting", required = true) => ({ sub, required, status });
  let plan = doc(1, "Workers run on your machine.", { gate: { state: "waiting", reason: "Waiting on u_a (1 of 2 required sign-offs).", required: 2, signed: 1, waiting_on: ["u_a"],
    reviewers: [{ ...row("u_b", "signed_off"), picked_after: 1 }, { ...row("u_a", "waiting"), you: true }, row("u_c", "waiting", false)] } });
  const decided: boolean[] = [];
  const client: PlansClient & PlanDocClient & VisualsClient & PlanSharingClient = { ...visuals, ...docWrites(() => plan), plan: async () => plan,
    sharePlan: async () => plan, setPlanReviewers: async () => plan, syncPlan: async () => plan, overridePlanPolicy: async () => plan,
    libraryPeople: async () => ({ people: [], me: "u_a" }), docScopes: async () => ({ scopes: [] }),
    planPeople: async () => ({ people: [] }),
    signOffPlan: async (id, rev) => {
      if (id !== plan.id || rev !== plan.rev) throw new Error("stale sign-off");
      return (plan = { ...plan, gate: { ...plan.gate!, state: "ready", reason: null, signed: 2, waiting_on: [],
        reviewers: plan.gate!.reviewers!.map((r) => r.you ? { ...r, status: "signed_off" } : r) } });
    },
    decidePlan: async (_id, verdict) => { decided.push(verdict.approved); return plan; },
    approvePlanVersion: async () => { decided.push(true); return versionReply(plan); } };
  const reader = (v: VisualDTO) => <PlanReader client={client} visual={v} onBack={() => {}} onChanged={() => {}} />;
  render(reader(visual));
  const build = (await screen.findByTestId("plan-approve")) as HTMLButtonElement;
  expect(build.disabled).toBe(true);
  expect(build.title).not.toContain("u_a");
  // u_b approved, then changed a pick: the approval stands, and the row is still marked.
  expect(screen.getAllByTestId("signoff-u_b").map((r) => [r.dataset.state, r.dataset.pickedAfter])).toContainEqual(["signed", "true"]);
  await openShare();
  expect(screen.getByTestId("share-person-u_a").dataset.state).toBe("waiting");
  expect(screen.getByTestId("share-person-u_c").dataset.signOff).toBe("optional");
  await act(async () => fireEvent.click(within(screen.getByTestId("share-person-u_a")).getByRole("button", { name: "Approve" })));
  expect(screen.getByTestId("share-person-u_a").dataset.state).toBe("signed_off");
  expect(screen.getByTestId("plan-approve").dataset.gate).toBe("ready");
  await act(async () => fireEvent.click(screen.getByTestId("plan-approve")));
  expect(decided).toEqual([true]);
});

/* A reader whose first verdict fails offline; `landed`: that verdict reached the Library anyway.
   Reads wait while `hold` is on. */
const offlineVerdict = (landed: boolean, design = false) => {
  let plan = doc(1, "Workers run on your machine.", design ? {
    sections: [{ id: "context", title: "Context", markdown: "Workers run on your machine." }],
    threads: [{ id: 1, kind: "comment", rev: 1, author: "person", text: "Keep the API small.", status: "open", at: 1,
      anchor: { kind: "text", section: "context", start: 0, end: 7, quote: "Workers", state: "current" } }],
  } : {});
  const sent: { rev: number; approved: boolean; note: string }[] = [];
  const held: ((ok: boolean) => void)[] = [];
  const reads = { hold: false };
  const client: PlansClient & PlanDocClient & VisualsClient = { ...visuals, ...docWrites(() => plan),
    plan: () => reads.hold ? new Promise<Plan>((resolve, reject) => held.push((ok) => ok ? resolve(plan)
      : reject(new DaemonError("library_offline", "Couldn't reach brindle Pro.", 503)))) : Promise.resolve(plan),
    decidePlan: async (_id, verdict) => {
      sent.push({ rev: verdict.rev, approved: verdict.approved, note: verdict.note ?? "" });
      if (sent.length === 1) throw new DaemonError("library_offline", "Couldn't reach brindle Pro.", 503);
      return plan;
    },
    // Approve is its own step; one that landed leaves the version approved, ready to build.
    approvePlanVersion: async () => {
      sent.push({ rev: plan.rev, approved: true, note: "" });
      if (sent.length === 1) {
        if (landed) plan = atPhase(plan, "approved");
        throw new DaemonError("library_offline", "Couldn't reach brindle Pro.", 503);
      }
      return versionReply(plan);
    } };
  return { sent, client, held, reads };
};

it("an approval the network stopped can be sent again through Approve once the plan is read back", async () => {
  const { sent, client, held, reads } = offlineVerdict(false);
  render(<PlanReader client={client} visual={visual} onBack={() => {}} onChanged={() => {}} />);
  const build = await screen.findByTestId("plan-approve");
  reads.hold = true;
  await act(async () => fireEvent.click(build));
  const note = screen.getByTestId("library-network");
  expect(note.dataset.state).toBe("offline");
  // It may have landed: nothing is offered until the plan has been read back.
  expect(within(note).queryByRole("button")).toBeNull();
  // The read back fails too: Try again only reads the plan again, and sends nothing.
  await act(async () => { for (const settle of held.splice(0)) settle(false); });
  await act(async () => fireEvent.click(within(screen.getByTestId("library-network")).getByRole("button", { name: "Try again" })));
  expect(sent).toHaveLength(1);
  expect(held).toHaveLength(1);
  expect(within(screen.getByTestId("library-network")).queryByRole("button")).toBeNull();
  // Once a read succeeds, Try again goes through Approve as it is now.
  reads.hold = false;
  await act(async () => { for (const settle of held.splice(0)) settle(true); });
  expect(sent).toHaveLength(1);
  await act(async () => fireEvent.click(within(screen.getByTestId("library-network")).getByRole("button", { name: "Try again" })));
  expect(sent).toEqual([{ rev: 1, approved: true, note: "" }, { rev: 1, approved: true, note: "" }]);
  expect(screen.queryByTestId("library-network")).toBeNull();
});

it("offers no Try again once the plan read back shows the stopped approval landed", async () => {
  const { sent, client } = offlineVerdict(true);
  render(<PlanReader client={client} visual={visual} onBack={() => {}} onChanged={() => {}} />);
  const build = await screen.findByTestId("plan-approve");
  await act(async () => fireEvent.click(build));
  await waitFor(() => expect(screen.queryByTestId("plan-approve")).toBeNull());
  const note = screen.queryByTestId("library-network");
  expect(note && within(note).queryByRole("button")).toBeFalsy();
  expect(sent).toHaveLength(1);
});

it("sends design doc feedback in one press without a popover and can send again after a failed write", async () => {
  const { sent, client } = offlineVerdict(false, true);
  render(<PlanReader client={client} visual={visual} onBack={() => {}} onChanged={() => {}} />);
  const footer = within(await screen.findByTestId("plan-verdict"));
  const secondary = footer.getByTestId("plan-send-back");
  await act(async () => fireEvent.click(secondary));
  expect(sent).toEqual([{ rev: 1, approved: false, note: "" }]);
  expect(screen.queryByRole("textbox", { name: "Note for the supervisor" })).toBeNull();
  const again = await within(screen.getByTestId("library-network")).findByRole("button", { name: "Try again" });
  await act(async () => fireEvent.click(again));
  expect(sent).toEqual([{ rev: 1, approved: false, note: "" }, { rev: 1, approved: false, note: "" }]);
});

it("a plan being written offers no sign-off, the same plan can be signed once proposed, and superseded or ended plans stay closed", async () => {
  let plan = doc(0, "", { state: "writing", sections: [] });
  const client: PlansClient & PlanDocClient & VisualsClient = { ...visuals, ...docWrites(() => plan), plan: async () => plan, decidePlan: async () => plan };
  const reader = (v: VisualDTO) => <PlanReader client={client} visual={v} onBack={() => {}} onChanged={() => {}} />;
  const view = render(reader(visual));
  expect((await screen.findByTestId("plan-decided")).dataset.state).toBe("writing");
  expect(screen.queryByTestId("plan-approve")).toBeNull();

  const hasReviewRail = () => screen.queryByTestId("review-rail") !== null;
  const draftHasReviewRail = hasReviewRail();
  plan = doc(1, "Workers run on your machine.", {
    sections: [{ id: "context", title: "Context", markdown: "Workers run on your machine." }],
  });
  await act(async () => view.rerender(reader({ ...visual, rev: 2 })));
  await screen.findByTestId("plan-approve");
  expect(screen.queryByTestId("plan-decided")).toBeNull();
  expect(draftHasReviewRail).toBe(hasReviewRail());

  plan = { ...plan, state: "superseded" };
  await act(async () => view.rerender(reader({ ...visual, rev: 3 })));
  await waitFor(() => expect(screen.getByTestId("plan-decided").dataset.state).toBe("superseded"));
  expect(screen.queryByTestId("plan-approve")).toBeNull();

  plan = { ...plan, state: "closed" };
  await act(async () => view.rerender(reader({ ...visual, rev: 4 })));
  await waitFor(() => expect(screen.getByTestId("plan-decided").dataset.state).toBe("closed"));
  expect(screen.getByTestId("plan-status").dataset.presentation).toBe("closed");
  expect(screen.getByText("Workers run on your machine.")).toBeTruthy();
  expect(screen.queryByTestId("plan-approve")).toBeNull();
  expect(screen.queryByTestId("plan-cancel")).toBeNull();
});

it("a design doc whose Team plan ended says so, once, and only then", async () => {
  const open = (plan: Plan) => render(<PlanReader client={{ ...visuals, ...docWrites(() => plan), plan: async () => plan, decidePlan: async () => plan }} visual={visual} onBack={() => {}} onChanged={() => {}} />);
  const shared = open(doc(1, "Workers run on your machine."));
  await screen.findByTestId("plan-approve");
  expect(screen.queryByTestId("plan-team-ended")).toBeNull();
  shared.unmount();
  open(doc(1, "Workers run on your machine.", { team_ended: true }));
  expect(await screen.findAllByTestId("plan-team-ended")).toHaveLength(1);
});

it("keeps the Approve label while an approval held before is queued, and withdrawn it waits on the gate again", async () => {
  // Approve waits for the reviewers (the engine refuses it while the gate is shut); an approval an
  // earlier build held shows queued until it is withdrawn.
  const gate = { state: "waiting" as const, required: 1, signed: 0, waiting_on: ["Maya"], can_hold_approval: true };
  let plan = doc(1, "Ready for review", { gate: { ...gate, approval_held: { rev: 1, waiting_on: ["Maya"] } }, decisions: [] });
  const calls: string[] = [];
  const client: PlansClient & PlanDocClient & VisualsClient = { ...visuals, ...docWrites(() => plan), ...versionSteps(() => plan, calls), plan: async () => plan,
    decidePlan: async () => plan, withdrawPlanApproval: async () => (plan = { ...plan, gate }) };
  render(<PlanReader client={client} visual={visual} onBack={() => {}} onChanged={() => {}} />);
  const approve = await screen.findByTestId("plan-approve");
  const label = approve.textContent;
  expect(approve.dataset.state).toBe("queued");
  await act(async () => fireEvent.click(screen.getByRole("link", { name: "Withdraw" })));
  expect(approve.textContent).toBe(label);
  expect(approve.dataset.state).toBe("blocked");
  await act(async () => fireEvent.click(approve));
  expect(calls).toEqual([]);
});

it("explains why a personal plan can't be shared, then opens Share when it has a Library link", async () => {
  const url = "https://pawdelta.com/api/brindle/v1/share-links/dsl_p";
  let plan = doc(1, "Workers run on your machine.");
  let inLibrary = false;
  const copies: string[] = [];
  Object.assign(navigator, { clipboard: { writeText: async () => {} } });
  const client = {
    ...visuals, ...docWrites(() => plan), plan: async () => plan, decidePlan: async () => plan,
    planShareLink: async () => ({ available: inLibrary, link: null }),
    copyPlanShareLink: async (id: string) => { copies.push(id); return { available: true, link: { url, created_at: 1, access: "anyone" as const } }; },
    revokePlanShareLink: async () => ({ available: true, link: null }),
  };
  const store = createAppStore();
  render(inTestStore(<PlanReader client={client} visual={visual} onBack={() => {}} onChanged={() => {}} />, store));
  await screen.findByTestId("plan-approve");
  await act(async () => {});
  await openShare();
  expect(screen.getByRole("dialog", { name: "Share" }).dataset.state).toBe("personal");
  fireEvent.mouseDown(screen.getByTestId("plan-doc"));
  expect(screen.queryByRole("dialog", { name: "Share" })).toBeNull();

  // Shared for review in this same reader: the plan now has its Library doc, and the menu its link.
  inLibrary = true;
  plan = { ...plan, gate: { state: "waiting", required: 1, signed: 0, waiting_on: ["u_r"], reviewers: [{ sub: "u_r", required: true, status: "waiting" }] } };
  await act(async () => {
    store.dispatch({ type: "stream", message: { type: "event", id: 1, ts: 1, kind: "visual.plan_changed", root_id: "boss", repo_root: null, agent_id: "boss", workspace_id: null, task_id: null, payload: { visual: plan.id } } });
  });
  await openShare();
  const panel = screen.getByRole("complementary", { name: "Share" });
  expect(panel.parentElement).toBe(screen.getByTestId("plan-doc").parentElement);
  expect(screen.queryByTestId("plan-review")).toBeNull();
  fireEvent.mouseDown(screen.getByTestId("plan-doc"));
  expect(panel.hidden).toBe(false);
  const link = await screen.findByTestId("share-link");
  await act(async () => fireEvent.click(within(link).getByRole("button", { name: "Copy link" })));
  expect(copies).toEqual([plan.id]);
  expect((within(screen.getByTestId("share-link")).getByRole("textbox") as HTMLInputElement).value).toBe(url);
  fireEvent.click(screen.getByRole("button", { name: "Close share" }));
  expect(panel.hidden).toBe(true);
});

it.each([
  ["signed_out", 402, "signed_out"],
  ["not_entitled", 402, "signed_out"],
  ["library_offline", 503, "library_offline"],
] as const)("keeps Share available when the scopes read fails with %s", async (code, status, reason) => {
  const plan = doc(1, "Read this");
  let available = false;
  const client = {
    ...unsharedClient(plan),
    docScopes: async () => {
      if (!available) throw new DaemonError(code, "Scopes unavailable", status);
      return { scopes: [{ kind: "group" as const, id: "core", name: "Core", can_share: true }] };
    },
    account: async () => ({ signed_in: false }),
    accountLogin: async () => ({ job: "j1", kind: "account.login" }),
  };
  render(inTestStore(<PlanReader client={client} visual={visual} onBack={() => {}} onChanged={() => {}} />, createAppStore()));
  await openShare();
  const popover = screen.getByRole("dialog", { name: "Share" });
  await waitFor(() => expect(popover.dataset.state).toBe(reason));
  const action = within(popover).getByRole("button");
  if (reason === "library_offline") {
    available = true;
    fireEvent.click(action);
    expect(await screen.findByRole("complementary", { name: "Share" })).toBeTruthy();
  }
});

it("switches from a personal org and opens Share even when the new org has no groups", async () => {
  const store = createAppStore();
  const personal = { id: "user", name: "Personal", personal: true, current: true, plan: "pro", role: "owner" };
  const team = { id: "work", name: "Work", personal: false, current: false, plan: "team", role: "owner" };
  let account: AccountInfo = { signed_in: true, plan: personal.plan, org_id: personal.id, orgs: [personal, team] };
  store.dispatch({ type: "account", account });
  const client = {
    ...unsharedClient(doc(1, "Read this")),
    docScopes: async () => ({ scopes: [] }),
    account: async () => account,
    switchOrg: async (org: string) => {
      if (org === team.id) account = { ...account, plan: team.plan, org_id: org,
        orgs: [{ ...personal, current: false }, { ...team, current: true }] };
      return { messages: [] };
    },
  };
  render(inTestStore(<PlanReader client={client} visual={visual} onBack={() => {}} onChanged={() => {}} />, store));
  await openShare();
  const popover = screen.getByRole("dialog", { name: "Share" });
  await waitFor(() => expect(popover.dataset.state).toBe("personal"));
  fireEvent.click(within(popover).getByRole("button"));
  expect(await screen.findByRole("complementary", { name: "Share" })).toBeTruthy();
  expect(store.getState().account?.org_id).toBe(team.id);
});

it("drops the previous org's link and an in-flight copy when the next org's link read fails", async () => {
  const store = createAppStore();
  const account = { signed_in: true, subject: "me", org_id: "one" };
  store.dispatch({ type: "account", account });
  const plan = doc(1, "Read this");
  const link: DesignShareLink = { available: true, link: { url: "https://example.test/one", created_at: 1, access: "anyone" } };
  let failRead!: (error: unknown) => void;
  let finishCopy!: (result: DesignShareLink) => void;
  const nextRead = new Promise<DesignShareLink>((_, reject) => { failRead = reject; });
  const copy = new Promise<DesignShareLink>((resolve) => { finishCopy = resolve; });
  const copied = vi.fn(async () => {});
  Object.assign(navigator, { clipboard: { writeText: copied } });
  const client = {
    ...visuals, ...docWrites(() => plan), plan: async () => plan, decidePlan: async () => plan,
    planShareLink: async () => store.getState().account?.org_id === "one" ? link : nextRead,
    copyPlanShareLink: () => copy, revokePlanShareLink: async () => ({ available: true, link: null }),
  };
  render(inTestStore(<PlanReader client={client} visual={visual} onBack={() => {}} onChanged={() => {}} />, store));
  await openShare();
  const linkPanel = await screen.findByTestId("share-link");
  fireEvent.click(within(linkPanel).getByRole("button", { name: "Copy link" }));
  expect(linkPanel.dataset.state).toBe("saving");
  await act(async () => store.dispatch({ type: "account", account: { ...account, org_id: "two" } }));
  expect(screen.queryByTestId("share-link")).toBeNull();
  await act(async () => finishCopy(link));
  expect(copied).not.toHaveBeenCalled();
  await act(async () => failRead(new DaemonError("library_offline", "Library unavailable", 503)));
  expect(screen.getByRole("dialog", { name: "Share" }).dataset.state).toBe("library_offline");
  expect(screen.queryByRole("complementary", { name: "Share" })).toBeNull();
});

it("keeps an invite through an account refresh and settles it if the Share surface changes", async () => {
  const store = createAppStore();
  const account = { signed_in: true, subject: "me", org_id: "work", plan: "team" };
  store.dispatch({ type: "account", account });
  const plan = doc(1, "Read this");
  let failScopes!: (error: unknown) => void;
  let finishInvite!: (result: Plan & { invite: ShareQueued }) => void;
  const scopesRead = new Promise<{ scopes: DocScope[] }>((_, reject) => { failScopes = reject; });
  const invite = new Promise<Plan & { invite: ShareQueued }>((resolve) => { finishInvite = resolve; });
  const receipts: string[] = [];
  const client = {
    ...unsharedClient(plan),
    libraryPeople: async () => ({ people: [{ sub: "sam", email: "sam@example.test" }] }),
    docScopes: async () => store.getState().account === account ? { scopes: [] } : scopesRead,
    invitePlanPerson: () => invite,
    ackPlanInvites: async (_id: string, ids: string[]) => { receipts.push(...ids); return { acknowledged: ids.length }; },
  };
  render(inTestStore(<PlanReader client={client} visual={visual} onBack={() => {}} onChanged={() => {}} />, store));
  await openShare();
  fireEvent.focus(await screen.findByTestId("share-search"));
  fireEvent.click(await within(await screen.findByTestId("share-result-sam")).findByRole("button"));
  await act(async () => fireEvent.click(screen.getByTestId("share-add-confirm")));
  expect(screen.getByTestId("share-person-sam").dataset.state).toBe("saving");
  await act(async () => store.dispatch({ type: "account", account: { ...account, name: "Updated" } }));
  expect(screen.getByRole("complementary", { name: "Share" })).toBeTruthy();
  expect(screen.getByTestId("share-person-sam").dataset.state).toBe("saving");
  await act(async () => failScopes(new DaemonError("library_offline", "Library unavailable", 503)));
  expect(screen.getByRole("dialog", { name: "Share" }).dataset.state).toBe("library_offline");
  await act(async () => finishInvite({ ...plan, invite: { sub: "sam", name: null, access: "comment", sign_off: null,
    op: "invite", state: "sharing", error: null, receipt: "invite-receipt", rev: plan.rev } }));
  expect(receipts).toEqual(["invite-receipt"]);
  expect(screen.getByTestId("plan-approve")).toHaveProperty("disabled", false);
});

it("a doc the Library can't confirm says why in plain words, with Sign in, and Stop sharing goes on to build", async () => {
  const said = "The engine's plain words for why.";
  let plan = doc(1, "Workers run on your machine.", { gate: { state: "ready", reason: null, required: 0, signed: 0, waiting_on: [], reviewers: [],
    unconfirmed: { reason: "sign_in", message: said, approval_held: true, can_stop_sharing: true } } });
  const calls: string[] = [];
  const client = { ...visuals, ...docWrites(() => plan), plan: async () => plan, decidePlan: async (_id: string, verdict: { approved: boolean }) => { calls.push(`decide ${verdict.approved}`); return plan; },
    // Unshared, the version is approved and then built, each its own step.
    approvePlanVersion: async (_id: string, version: number) => { calls.push(`approve ${version}`); return versionReply(plan = atPhase(plan, "approved")); },
    buildPlanVersion: async (_id: string, version: number) => { calls.push(`build ${version}`); return versionReply(plan = { ...atPhase(plan, "building"), state: "approved" }); },
    sharePlan: async () => plan, setPlanReviewers: async () => plan, syncPlan: async () => plan, signOffPlan: async () => plan, overridePlanPolicy: async () => plan, docScopes: async () => ({ scopes: [] }), libraryPeople: async () => ({ people: [] }),
    stopSharingPlan: async () => { calls.push("stop"); return plan; },
    accountLogin: async () => { calls.push("login"); return { job: "j1", kind: "account.login" }; } };
  render(<StoreContext.Provider value={createAppStore()}><PlanReader client={client} visual={visual} onBack={() => {}} onChanged={() => {}} /></StoreContext.Provider>);
  const why = await screen.findByTestId("plan-unconfirmed");
  expect(why.dataset.reason).toBe("sign_in");
  expect(why.dataset.held).toBe("true");
  expect(why.textContent).toContain(said);
  await act(async () => fireEvent.click(within(why).getByRole("button", { name: "Sign in" })));
  await act(async () => fireEvent.click(within(why).getByRole("button", { name: "Stop sharing and build" })));
  expect(calls).toEqual(["login", "stop", "approve 1", "build 1"]);
});

/* A design doc held by one org rule, "security", and a fake Library whose answers carry what was written. */
type Override = { policy: string; reason: string; stand_in?: string; until?: number };
const policyRow = (name: string, more = {}) => ({ org_id: "org_1", policy: name, name, approvals: 1, eligible: 6, needs_kind: "team", needs_name: "Security", when: "paths", matched: ["billing/meter.py"], status: "waiting" as "waiting" | "signed_off" | "waived", ...more });
const policyDoc = (rev: number, security = {}, others: ReturnType<typeof policyRow>[] = []) => doc(rev, "Workers run on your machine.", { gate: { state: "waiting", reason: "Waiting on security (1 of 2 required sign-offs).", required: 2, signed: 1, waiting_on: ["security"],
  reviewers: [{ sub: "u_b", required: true, status: "signed_off" }, { sub: null, name: "security", required: true, status: "waiting" }], policies: [policyRow("security", security), ...others] } });
const policyReader = (now: () => Plan, library: { admin_org: string | null; me?: string; people?: LibraryPerson[] }, override: (body: Override) => Plan = now, signOff: () => Plan = now) => {
  const client = { ...visuals, ...docWrites(now), plan: async () => now(), decidePlan: async () => now(),
    sharePlan: async () => now(), setPlanReviewers: async () => now(), syncPlan: async () => now(), docScopes: async () => ({ scopes: [] }),
    libraryPeople: async () => ({ people: [], ...library }), signOffPlan: async () => signOff(), overridePlanPolicy: async (_id: string, body: Override) => override(body) };
  return (v: VisualDTO) => <PlanReader client={client} visual={v} onBack={() => {}} onChanged={() => {}} />;
};

it("org policies are locked rows that show a waiver, and only an admin of that org is offered an override", async () => {
  const waived = policyRow("staff", { status: "waived", waiver: { by: "dana", reason: "Offsite" } });
  let plan = policyDoc(1, {}, [waived]);
  const waive = (body: Override) => (plan = policyDoc(1, { status: "waived", waiver: { by: "you", reason: body.reason } }, [waived]));

  const member = render(policyReader(() => plan, { admin_org: null, people: [{ sub: "sam", email: "sam@x" }] }, waive)(visual));
  await openShare();
  const row = await screen.findByTestId("plan-policy-security");
  expect(screen.getByTestId("plan-status").dataset.held).toBe("policy");
  expect(screen.queryByTestId("share-person-security")).toBeNull();
  expect(screen.getByTestId("plan-policy-staff").dataset.status).toBe("waived");
  expect(screen.getByTestId("plan-policy-staff").textContent).toContain("Offsite");
  await act(async () => {});
  expect(within(row).queryByRole("button", { name: "Waive once" })).toBeNull();
  member.unmount();

  render(policyReader(() => plan, { admin_org: "org_1", people: [{ sub: "sam", email: "sam@x" }] }, waive)(visual));
  await openShare();
  const adminRow = await screen.findByTestId("plan-policy-security");
  await within(adminRow).findByRole("button", { name: "Waive once" });
  expect(within(screen.getByTestId("plan-policy-staff")).queryByRole("button", { name: "Waive once" })).toBeNull();
  fireEvent.click(within(adminRow).getByRole("button", { name: "Waive once" }));
  fireEvent.change(within(adminRow).getByRole("textbox", { name: "Reason" }), { target: { value: "Pen test on hold" } });
  await act(async () => fireEvent.click(within(screen.getByTestId("plan-policy-override-security")).getByRole("button", { name: "Waive once" })));
  expect(screen.getByTestId("plan-policy-security").dataset.status).toBe("waived");
  expect(screen.getByTestId("plan-policy-security").textContent).toContain("Pen test on hold");
});

it("a waiver begun on one revision can't be sent over a newer one", async () => {
  let plan = policyDoc(1);
  let sent = 0;
  const reader = policyReader(() => plan, { admin_org: "org_1" }, () => { sent += 1; return plan; });
  const view = render(reader(visual));
  await openShare();
  const row = await screen.findByTestId("plan-policy-security");
  fireEvent.click(await within(row).findByRole("button", { name: "Waive once" }));
  fireEvent.change(within(row).getByRole("textbox", { name: "Reason" }), { target: { value: "Fine as it stood" } });

  plan = policyDoc(2);
  await act(async () => view.rerender(reader({ ...visual, rev: 2 })));
  expect(screen.getByTestId("plan-doc").dataset.revision).toBe("2");
  const draft = screen.getByTestId("plan-policy-override-security");
  expect(draft.dataset.stale).toBe("true");
  await act(async () => fireEvent.click(within(draft).getByRole("button", { name: "Waive once" })));
  expect(sent).toBe(0);
});

it("an admin can name themself as the only stand-in, and the rule waits until they sign", async () => {
  const me = "user_1";
  let plan = policyDoc(1);
  const reader = policyReader(() => plan, { admin_org: "org_1", me },
    (body) => (plan = policyDoc(1, { stand_ins: [{ stand_in: body.stand_in!, until: body.until! }] })),
    () => (plan = policyDoc(1, { status: "signed_off", met_by: [me], stand_ins: [{ stand_in: me, until: 4_000_000_000 }] })));
  render(reader(visual));
  await openShare();
  const row = await screen.findByTestId("plan-policy-security");
  fireEvent.click(await within(row).findByRole("button", { name: "Name a stand-in" }));
  fireEvent.change(within(row).getByRole("combobox", { name: "Stand-in" }), { target: { value: me } });
  fireEvent.change(within(row).getByLabelText("Stands in until"), { target: { value: "2096-01-01" } });
  fireEvent.change(within(row).getByRole("textbox", { name: "Reason" }), { target: { value: "Alex is away" } });
  await act(async () => fireEvent.click(within(screen.getByTestId("plan-policy-override-security")).getByRole("button", { name: "Name stand-in" })));
  expect(screen.getByTestId("plan-policy-security").dataset.status).toBe("waiting");

  await act(async () => fireEvent.click(within(screen.getByTestId("plan-policy-security")).getByRole("button", { name: "Approve" })));
  expect(screen.getByTestId("plan-policy-security").dataset.status).toBe("signed_off");
});

it("a design doc edit or comment begun on older text isn't sent over a newer revision's", async () => {
  let now = doc(1, "Workers run on your machine.", { phase: "draft" });
  const calls: string[] = [];
  const client: PlansClient & PlanDocClient & VisualsClient = {
    ...visuals, ...docWrites(() => now), plan: async () => now, decidePlan: async () => now,
    editPlan: async () => { calls.push("edit"); return now; },
    commentPlan: async () => { calls.push("comment"); return now; },
  };
  const reader = (v: VisualDTO) => <PlanReader client={client} visual={v} onBack={() => {}} onChanged={() => {}} />;
  const view = render(reader(visual));
  // On revision 1: a comment begun on a highlight, and the section opened for editing.
  const text = (await screen.findByText("Workers run on your machine.")).firstChild!;
  const range = document.createRange();
  range.setStart(text, 0);
  range.setEnd(text, 7);
  window.getSelection()!.removeAllRanges();
  window.getSelection()!.addRange(range);
  fireEvent.mouseUp(screen.getByTestId("plan-doc"));
  fireEvent.click(within(screen.getByRole("toolbar")).getByRole("button", { name: "Comment" }));
  fireEvent.change(within(screen.getByTestId("thread-draft")).getByRole("textbox"), { target: { value: "Whose?" } });
  fireEvent.click(screen.getByRole("radio", { name: "Editing" }));
  fireEvent.click(screen.getByRole("button", { name: "Edit Summary" }));
  fireEvent.change(screen.getByLabelText("Text of Summary"), { target: { value: "Workers run on my machine." } });
  // The supervisor's revision 2 rewrites the section under both.
  now = doc(2, "Workers run on a machine the customer controls.", { phase: "draft" });
  await act(async () => view.rerender(reader({ ...visual, rev: 2 })));
  expect(screen.getByTestId("plan-doc").dataset.revision).toBe("2");
  expect(screen.getByTestId("plan-edit-box").getAttribute("data-stale")).toBe("true");
  expect(screen.getByTestId("thread-draft").getAttribute("data-stale")).toBe("true");
  await act(async () => fireEvent.click(screen.getByRole("button", { name: "Save" })));
  await act(async () => fireEvent.submit(screen.getByTestId("thread-draft")));
  expect(calls).toEqual([]);
});

it.each([
  ["an insertion after an emoji is placed in the engine's code points", "🚀 abc", "🚀X abc", { start: 1, before: "", after: "X" }],
  ["two emoji alike in their first half are swapped whole", "a🚀b", "a🚁b", { start: 1, before: "🚀", after: "🚁" }],
  ["two emoji alike in their second half are swapped whole", "a😀", "a🈀", { start: 1, before: "😀", after: "🈀" }],
])("a design doc edit sends only what changed: %s", (_case, source, next, change) => {
  expect(changeBetween(source, next)).toEqual(change);
});

it("the policies shown before a first share are those of the revision on screen, whatever answers late", async () => {
  let now = doc(1, "Workers run on your machine.");
  const asked: { rev: number; reply(rows: string[]): void }[] = [];
  const row = (policy: string) => ({ org_id: "org_1", policy, name: policy, note: null, when: "paths", label: null, paths: [], matched: ["x"], needs_kind: "team", needs_name: "Security", approvals: 1, eligible: 6 });
  const client = { ...visuals, ...docWrites(() => now), plan: async () => now, decidePlan: async () => now,
    sharePlan: async () => now, setPlanReviewers: async () => now, syncPlan: async () => now, signOffPlan: async () => now, overridePlanPolicy: async () => now,
    docScopes: async () => ({ scopes: [{ kind: "group", id: "g", name: "Core", can_share: true }] }), libraryPeople: async () => ({ people: [] }),
    planPeople: async () => ({ people: [] }), planAccess: async () => ({ shared: false, kept_here: true, scopes: [], people: [] }),
    invitePlanPerson: async () => now, setPlanPersonAccess: async () => now, setPlanPersonSignOff: async () => now, removePlanPerson: async () => now, removePlanScope: async () => now,
    previewPlanPolicies: () => new Promise<{ policies: ReturnType<typeof row>[] }>((resolve) => { asked.push({ rev: now.rev, reply: (names) => resolve({ policies: names.map(row) }) }); }) };
  const reader = (v: VisualDTO) => <PlanReader client={client} visual={v} onBack={() => {}} onChanged={() => {}} />;
  const view = render(reader(visual));
  await openShare();
  await waitFor(() => expect(asked).toHaveLength(1));

  now = doc(2, "Workers run on a machine the customer controls.");
  await act(async () => view.rerender(reader({ ...visual, rev: 2 })));
  await waitFor(() => expect(asked).toHaveLength(2));
  await act(async () => asked[0].reply(["stale-rule"]));
  expect(screen.queryByTestId("plan-policy-preview")).toBeNull();
  await act(async () => asked[1].reply(["fresh-rule"]));
  expect(screen.getByTestId("plan-policy-preview-fresh-rule")).toBeTruthy();
  expect(screen.queryByTestId("plan-policy-preview-stale-rule")).toBeNull();
});

it("sends a suggestion's reason as a comment on its anchor when the doc has no change", async () => {
  let plan = doc(1, "🦊 Workers run on your machine.");
  const client: PlansClient & PlanDocClient & VisualsClient = {
    ...visuals, ...docWrites(() => plan), plan: async () => plan, decidePlan: async () => plan,
    commentPlan: async (_id, rev, anchor, text, question) => (plan = { ...plan, threads: [
      { id: 1, kind: "comment", rev, anchor: { ...anchor, state: "current" }, author: "person", text, question, status: "open", at: 1 },
    ] }),
  };
  render(<PlanReader client={client} visual={visual} onBack={() => {}} onChanged={() => {}} />);
  const words = (await screen.findByText("🦊 Workers run on your machine.")).firstChild!;
  const range = document.createRange();
  range.setStart(words, 3);
  range.setEnd(words, 10);
  window.getSelection()!.removeAllRanges();
  window.getSelection()!.addRange(range);
  fireEvent.mouseUp(screen.getByTestId("plan-doc"));
  fireEvent.click(within(screen.getByRole("toolbar", { name: "For the highlighted text" })).getByRole("button", { name: "Suggest edit" }));
  const box = await screen.findByLabelText("Suggestion to Summary");
  const editor = EditorView.findFromDOM(box.closest<HTMLElement>(".cm-editor")!)!;
  expect(document.activeElement).toBe(editor.contentDOM);
  expect(editor.state.selection.main.from).toBe(3);
  expect(editor.state.selection.main.to).toBe(10);
  const card = screen.getByTestId("thread-draft");
  fireEvent.change(within(card).getByRole("textbox", { name: "Why (optional)" }), { target: { value: "  Does this include a rented VM?  " } });
  const send = within(card).getByRole<HTMLButtonElement>("button", { name: "Send as comment" });
  expect(send.disabled).toBe(false);
  await act(async () => fireEvent.click(send));
  const thread = screen.getByTestId("thread-1");
  expect(thread.dataset.kind).toBe("comment");
  expect(plan.threads?.[0]).toMatchObject({ text: "Does this include a rented VM?", anchor: { kind: "text", section: "summary", start: 2, quote: "Workers" }, question: false });
  expect(screen.queryByTestId("thread-draft")).toBeNull();
  expect(screen.queryByTestId("plan-suggest-box")).toBeNull();
});

it("types a suggestion on the page as a tracked change, formats it there, and sends it with the card's reason", async () => {
  const plan = doc(1, "Workers run on your machine.");
  const sent: unknown[] = [];
  const client: PlansClient & PlanDocClient & VisualsClient = { ...visuals, ...docWrites(() => plan), plan: async () => plan, decidePlan: async () => plan,
    suggestPlan: async (_id, rev, change, text) => { sent.push([rev, change, text]); return plan; } };
  render(<PlanReader client={client} visual={visual} onBack={() => {}} onChanged={() => {}} />);
  const words = (await screen.findByText("Workers run on your machine.")).firstChild!;
  const range = document.createRange();
  range.setStart(words, 0);
  range.setEnd(words, 7);
  window.getSelection()!.removeAllRanges();
  window.getSelection()!.addRange(range);
  fireEvent.mouseUp(screen.getByTestId("plan-doc"));
  fireEvent.click(within(screen.getByRole("toolbar", { name: "For the highlighted text" })).getByRole("button", { name: "Suggest edit" }));
  // The section opens where it reads, the highlighted word selected: typing replaces it, tracked.
  const box = await screen.findByLabelText("Suggestion to Summary");
  const editor = EditorView.findFromDOM(box.closest<HTMLElement>(".cm-editor")!)!;
  await act(async () => editor.dispatch(editor.state.replaceSelection("Agents")));
  // Only what differs is tracked: the two words share their "s".
  expect(box.querySelector(".cm-sg-del")?.textContent).toBe("Worker");
  expect(box.querySelector(".cm-sg-ins")?.textContent).toBe("Agent");
  // The formatting toolbar writes into it: the new word made bold.
  await act(async () => editor.dispatch({ selection: { anchor: 0, head: 6 } }));
  fireEvent.focus(editor.contentDOM);
  await act(async () => fireEvent.click(within(screen.getByRole("toolbar", { name: "Formatting" })).getByRole("button", { name: "Bold" })));
  // Its key does the same: bold off, then on again.
  await act(async () => void fireEvent.keyDown(editor.contentDOM, { key: "b", ctrlKey: true }));
  expect(editor.state.doc.toString()).not.toContain("**");
  await act(async () => void fireEvent.keyDown(editor.contentDOM, { key: "b", ctrlKey: true }));
  const card = screen.getByTestId("thread-draft");
  expect(within(card).getByTestId("suggestion-change").textContent).toBe("Workers → **Agents**");
  fireEvent.change(within(card).getByRole("textbox", { name: "Why (optional)" }), { target: { value: "They are agents now." } });
  await act(async () => fireEvent.click(within(screen.getByTestId("plan-verdict")).getByRole("button", { name: "Send 1 suggestion" })));
  expect(sent).toEqual([[1, { section: "summary", start: 0, before: "Workers", after: "**Agents**" }, "They are agents now."]]);
});

it("zooms the plan's body with the keys and the control, and remembers the level for the next plan", async () => {
  const plan = doc(1, "Read this");
  const client = { ...visuals, ...docWrites(() => plan), plan: async () => plan, decidePlan: async () => plan };
  const open = () => render(<PlanReader client={client} visual={visual} onBack={() => {}} onChanged={() => {}} />);
  const zoom = async () => Number((await screen.findByTestId("plan-doc")).querySelector("article")!.dataset.zoom);
  const view = open();
  expect(await zoom()).toBe(1);
  fireEvent.keyDown(await screen.findByTestId("plan-doc"), { key: "=", metaKey: true });
  expect(await zoom()).toBe(1.25);
  // A shortcut from outside the reader is the page's own, not the reader's.
  const outside = new KeyboardEvent("keydown", { key: "=", metaKey: true, bubbles: true, cancelable: true });
  document.body.dispatchEvent(outside);
  expect(outside.defaultPrevented).toBe(false);
  expect(await zoom()).toBe(1.25);
  expect(screen.getByTestId("visual-zoom-reset").textContent).toContain("125");
  fireEvent.click(screen.getByRole("button", { name: "Zoom in" }));
  expect(await zoom()).toBe(1.56);
  // The next plan opens as this one was left; ⌘0 puts it back.
  view.unmount();
  open();
  expect(await zoom()).toBe(1.56);
  fireEvent.keyDown(await screen.findByTestId("plan-doc"), { key: "0", ctrlKey: true });
  expect(await zoom()).toBe(1);
});
