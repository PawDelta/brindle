import { act, cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { createElement } from "react";
import { afterEach, expect, it } from "vitest";
import type { DaemonClient, Plan, ShareAccess, VisualDTO } from "../../../api/client";
import { DaemonContext } from "../../../api/context";
import { createAppStore } from "../../../store/store";
import { FakeDaemon } from "../../../test/fakeDaemon";
import { inTestStore } from "../../../test/harness";
import { PlanReader } from "./PlanReader";
import type { PlanReaderClient } from "./readerClient";
import planReaderSource from "./PlanReader.tsx?raw";
import sharedReaderSource from "./SharedDesignReader.tsx?raw";
import linkReaderSource from "./SharedLinkReader.tsx?raw";
import sharePanelSource from "./SharePanel.tsx?raw";
import docBarSource from "./DocBar.tsx?raw";
import docSourceSource from "./docSource.ts?raw";
import readerClientSource from "./readerClient.ts?raw";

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

it("freezes a version and approves it on a host whose live channel carries the review without co-editing", async () => {
  const daemon = new FakeDaemon();
  const live = daemon.client();
  const plan: Plan = { id: visual.id, session: "boss", title: "Review", rev: 7, state: "open", markdown: "Text", lede: "Text", sections: [], decisions: [], split: [], queued: 0, created_at: 1,
    gate: { state: "waiting", required: 1, signed: 0, waiting_on: ["Bo"], reviewers: [{ sub: "Bo", you: true, required: true, status: "waiting" }] } };
  daemon.seedLive(visual.id, { lede: "Text" }, { plan, me: "Bo", author: "Ann" });
  const approvals: (number | undefined)[] = [];
  const host: PlanReaderClient = {
    visualLive: live.visualLive.bind(live), liveReviewOnly: true, plan: live.plan.bind(live), syncPlan: live.syncPlan.bind(live),
    commentPlan: async () => plan, replyPlan: async () => plan, resolvePlanThread: async () => plan, suggestPlan: async () => plan, acceptPlanSuggestion: async () => plan, rejectPlanSuggestion: async () => plan, editPlan: async () => plan, confirmPlan: async () => plan,
    sharePlan: async () => plan, setPlanReviewers: async () => plan, overridePlanPolicy: async () => plan,
    docScopes: async () => ({ scopes: [] }), libraryPeople: async () => ({ people: [], me: "Bo" }), planPeople: async () => ({ people: [] }),
    signOffPlan: (id, rev, version) => { approvals.push(version); return live.signOffPlan(id, rev, version); },
  };
  const touched = renderReader(host);
  await settle();
  // No co-editing on this host: the text is never typed live.
  expect((screen.getByRole("radio", { name: "Editing" }) as HTMLButtonElement).disabled).toBe(true);
  fireEvent.click(screen.getByRole("button", { name: "Share" }));
  const ownApprove = () => within(screen.getByTestId("share-person-Bo")).getByRole<HTMLButtonElement>("button", { name: "Approve" });
  expect(ownApprove().disabled).toBe(true);
  fireEvent.click(screen.getByRole("button", { name: "Freeze for approval" }));
  await settle();
  const frozen = daemon.liveState(visual.id).version!.id;
  expect(ownApprove().disabled).toBe(false);
  fireEvent.click(ownApprove());
  await settle();
  expect(approvals).toEqual([frozen]);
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
  for (const source of [planReaderSource, sharedReaderSource, linkReaderSource, sharePanelSource, docBarSource, docSourceSource, readerClientSource]) {
    expect(source).not.toMatch(/api\/context|useDaemon|DaemonContext/);
    // Only `import type` may name api/client: nothing of the daemon's client module runs in the reader.
    expect(source).not.toMatch(/import\s+(?!type\b)[^;]*from\s+"[./]*api\/client"/);
  }
});
