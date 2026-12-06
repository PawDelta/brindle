import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { createElement } from "react";
import { afterEach, expect, it } from "vitest";
import type { DaemonClient, LiveDocState, Plan, ShareAccess, VisualDTO } from "../../../api/client";
import { DaemonContext } from "../../../api/context";
import { createAppStore } from "../../../store/store";
import { inTestStore } from "../../../test/harness";
import { PlanReader } from "./PlanReader";
import type { LiveReviewHandlers, PlanReaderClient } from "./readerClient";
import planReaderSource from "./PlanReader.tsx?raw";
import sharedReaderSource from "./SharedDesignReader.tsx?raw";
import linkReaderSource from "./SharedLinkReader.tsx?raw";
import sharePanelSource from "./SharePanel.tsx?raw";
import docBarSource from "./DocBar.tsx?raw";
import docSourceSource from "./docSource.ts?raw";
import readerClientSource from "./readerClient.ts?raw";
import docPresenceSource from "./DocPresence.tsx?raw";
import docEditorSource from "./DocEditor.tsx?raw";

afterEach(cleanup);

const visual: VisualDTO = { id: "v_plan", session: "boss", title: "Presets", by: "supervisor", kind: "plan", rev: 1, kept: false, unread: false, created_at: 1 };
const PASSAGE = "Workers run on your machine.";
const settle = async () => {
  for (let i = 0; i < 10; i++) await act(async () => {});
};
/* The reader on a host's client, inside a daemon context that records any use of it. */
const renderReader = (host: PlanReaderClient) => {
  const touched: PropertyKey[] = [];
  const daemon = new Proxy({}, { get: (_t, key) => { touched.push(key); return undefined; } }) as DaemonClient;
  render(inTestStore(createElement(DaemonContext.Provider, { value: daemon },
    createElement(PlanReader, { client: host, visual, onBack: () => {}, onChanged: () => {} })), createAppStore()));
  return touched;
};

it("renders the reader on a host without the app: comments, sharing and Approve go through its client, Build opens brindle, and the daemon is never used", async () => {
  // A shared plan waiting on this person's own approval.
  let plan: Plan = { id: visual.id, session: "boss", title: "Cloud workers", rev: 1, state: "open", markdown: "…", lede: "", queued: 0, created_at: 1, split: [],
    sections: [{ id: "summary", title: "Summary", markdown: PASSAGE }], decisions: [], threads: [],
    gate: { state: "waiting", reason: null, required: 1, signed: 0, waiting_on: ["u_me"], reviewers: [{ sub: "u_me", required: true, status: "waiting", you: true }] } };
  let access: ShareAccess = { shared: true, kept_here: true, scopes: [], people: [] };
  const calls: string[] = [];
  const now = async () => plan;
  // The web host: every server call the reader makes, none of the app-only ones (decidePlan,
  // keep, workers, the live text), and an Open in brindle of its own.
  const host: PlanReaderClient = {
    plan: now, replyPlan: now, resolvePlanThread: now, suggestPlan: now, acceptPlanSuggestion: now, rejectPlanSuggestion: now, editPlan: now, confirmPlan: now,
    commentPlan: async (_id, _rev, _anchor, text) => { calls.push(`comment ${text}`); return plan; },
    sharePlan: now, setPlanReviewers: now, syncPlan: now, overridePlanPolicy: now,
    libraryPeople: async () => ({ people: [{ sub: "sam", email: "sam@example.test" }], me: "u_me" }), docScopes: async () => ({ scopes: [] }), planPeople: async () => ({ people: [] }),
    planAccess: async () => access,
    invitePlanPerson: async (_id, sub, level) => {
      calls.push(`share ${sub} ${level}`);
      access = { ...access, people: [...access.people, { sub, name: null, access: level, sign_off: null }] };
      return plan;
    },
    setPlanPersonAccess: now, setPlanPersonSignOff: now, removePlanPerson: now, removePlanScope: now,
    signOffPlan: async () => {
      calls.push("approve");
      return (plan = { ...plan, gate: { ...plan.gate!, state: "ready", signed: 1, waiting_on: [], reviewers: [{ sub: "u_me", required: true, status: "signed_off", you: true }] } });
    },
    openInApp: () => calls.push("open in app"),
  };
  const touched = renderReader(host);

  // Build and Send back are the app's: the host offers its Open in brindle instead.
  const open = await screen.findByTestId("plan-open-in-app");
  expect(screen.queryByTestId("plan-build")).toBeNull();
  expect(screen.queryByTestId("plan-send-back")).toBeNull();
  fireEvent.click(open);

  // A comment on a passage.
  const text = (await screen.findByText(PASSAGE)).firstChild!;
  const range = document.createRange();
  range.setStart(text, 0);
  range.setEnd(text, 7);
  window.getSelection()!.removeAllRanges();
  window.getSelection()!.addRange(range);
  fireEvent.mouseUp(screen.getByTestId("plan-doc"));
  fireEvent.click(screen.getByRole("toolbar").querySelector<HTMLElement>('[data-action="comment"]')!);
  const draft = screen.getByTestId("thread-draft");
  fireEvent.change(within(draft).getByRole("textbox"), { target: { value: "Which machine?" } });
  await act(async () => fireEvent.click(within(draft).getByRole("button", { name: "Comment" })));

  // Share with a teammate: the host's Library has them afterwards, and the panel shows them.
  fireEvent.click(screen.getByRole("button", { name: "Share" }));
  fireEvent.focus(await screen.findByTestId("share-search"));
  fireEvent.click(await within(await screen.findByTestId("share-result-sam")).findByRole("button"));
  await act(async () => fireEvent.click(screen.getByTestId("share-add-confirm")));
  await settle();
  expect(access.people.map((p) => p.sub)).toEqual(["sam"]);
  expect(screen.getByTestId("share-person-sam")).toBeTruthy();

  // Approve from this person's own row.
  await act(async () => fireEvent.click(within(screen.getByTestId("share-person-u_me")).getByRole("button", { name: "Approve" })));
  expect(screen.getByTestId("share-person-u_me").dataset.state).toBe("signed_off");

  expect(calls).toEqual(["open in app", "comment Which machine?", "share sam comment", "approve"]);
  expect(touched).toEqual([]);
});

it("freezes a version and approves it through the host's live review, with no live channel and no co-editing", async () => {
  const plan: Plan = { id: visual.id, session: "boss", title: "Review", rev: 7, state: "open", markdown: "Text", lede: "Text", sections: [], decisions: [], split: [], queued: 0, created_at: 1,
    gate: { state: "waiting", required: 1, signed: 0, waiting_on: ["Bo"], reviewers: [{ sub: "Bo", you: true, required: true, status: "waiting" }] } };
  // The Library's review as a web host would give it: its state, and Freeze (POST /freeze).
  let review: LiveDocState = { author: "Ann", lock: null, version: null };
  let tell: LiveReviewHandlers | null = null;
  const approvals: (number | undefined)[] = [];
  const now = async () => plan;
  const host: PlanReaderClient = {
    // The review's first state comes later (below): the plan says nothing of a live draft before it.
    liveReview: (_id, handlers) => {
      tell = handlers;
      return {
        freeze: () => { review = { ...review, lock: "sign_off", version: { id: 3, writers: [], signOffs: [], snapshot: "" } }; tell?.onState(review); },
        reopen: () => {},
        refresh: () => tell?.onState(review),
        close: () => { tell = null; },
      };
    },
    plan: now, syncPlan: now, commentPlan: now, replyPlan: now, resolvePlanThread: now, suggestPlan: now, acceptPlanSuggestion: now, rejectPlanSuggestion: now, editPlan: now, confirmPlan: now,
    sharePlan: now, setPlanReviewers: now, overridePlanPolicy: now,
    docScopes: async () => ({ scopes: [] }), libraryPeople: async () => ({ people: [], me: "Bo" }), planPeople: async () => ({ people: [] }),
    signOffPlan: async (_id, _rev, version) => {
      approvals.push(version);
      review = { ...review, version: { ...review.version!, signOffs: ["Bo"] } };
      return plan;
    },
  };
  expect(host.visualLive).toBeUndefined();
  const touched = renderReader(host);
  await settle();
  // No co-editing on this host: the text is never typed live, before the review's first state and after.
  const editing = () => (screen.getByRole("radio", { name: "Editing" }) as HTMLButtonElement).disabled;
  expect(editing()).toBe(true);
  await waitFor(() => expect(tell).not.toBeNull());
  await act(async () => tell!.onState(review));
  expect(editing()).toBe(true);
  fireEvent.click(screen.getByRole("button", { name: "Share" }));
  const ownApprove = () => within(screen.getByTestId("share-person-Bo")).getByRole<HTMLButtonElement>("button", { name: "Approve" });
  expect(ownApprove().disabled).toBe(true);
  await act(async () => fireEvent.click(screen.getByRole("button", { name: "Freeze for approval" })));
  expect(ownApprove().disabled).toBe(false);
  await act(async () => fireEvent.click(ownApprove()));
  await settle();
  expect(approvals).toEqual([3]);
  expect(screen.getByTestId("share-person-Bo").dataset.state).toBe("signed_off");
  expect(touched).toEqual([]);
});

it("offers the host's Open in brindle in the planning doc's Viewing menu", async () => {
  const plan: Plan = { id: visual.id, session: "boss", title: "Webhooks", rev: 1, state: "open", markdown: "…", lede: "", queued: 0, created_at: 1, split: [],
    sections: [{ id: "context", title: "Context", markdown: PASSAGE }], decisions: [], threads: [] };
  const opened: string[] = [];
  const now = async () => plan;
  renderReader({ plan: now, commentPlan: now, replyPlan: now, resolvePlanThread: now, suggestPlan: now, acceptPlanSuggestion: now, rejectPlanSuggestion: now, editPlan: now, confirmPlan: now,
    openInApp: () => opened.push("menu") });
  fireEvent.click(await screen.findByText("Viewing", { exact: false }));
  fireEvent.click(within(screen.getByTestId("plan-mode-menu")).getByTestId("doc-open-in-app"));
  expect(opened).toEqual(["menu"]);
});

it("the reader's files take their server from the reader client: no daemon context, and only types from the daemon client", () => {
  // The reader's own files, and the live review and suggestion editor it loads.
  for (const source of [planReaderSource, sharedReaderSource, linkReaderSource, sharePanelSource, docBarSource, docSourceSource, readerClientSource,
    docPresenceSource, docEditorSource]) {
    expect(source).not.toMatch(/api\/context|useDaemon|DaemonContext/);
    // Only `import type` may name api/client: nothing of the daemon's client module runs in the reader.
    expect(source).not.toMatch(/import\s+(?!type\b)[^;]*from\s+"[./]*api\/client"/);
  }
});
