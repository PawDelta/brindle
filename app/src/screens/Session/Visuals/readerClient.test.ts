import { act, cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { createElement } from "react";
import { afterEach, expect, it } from "vitest";
import type { DaemonClient, Plan, VisualDTO } from "../../../api/client";
import { DaemonContext } from "../../../api/context";
import { createAppStore } from "../../../store/store";
import { inTestStore } from "../../../test/harness";
import { PlanReader } from "./PlanReader";
import type { PlanReaderClient } from "./readerClient";
import planReaderSource from "./PlanReader.tsx?raw";
import sharedReaderSource from "./SharedDesignReader.tsx?raw";
import sharePanelSource from "./SharePanel.tsx?raw";
import docBarSource from "./DocBar.tsx?raw";

afterEach(cleanup);

const visual: VisualDTO = { id: "v_plan", session: "boss", title: "Presets", by: "supervisor", kind: "plan", rev: 1, kept: false, unread: false, created_at: 1 };
const PASSAGE = "Workers run on your machine.";

it("renders the reader on a host without the app: comments, Approve and Share go through its client, Build opens brindle, and the daemon is never used", async () => {
  // A shared plan waiting on this person's own approval.
  let plan: Plan = { id: visual.id, session: "boss", title: "Cloud workers", rev: 1, state: "open", markdown: "…", lede: "", queued: 0, created_at: 1, split: [],
    sections: [{ id: "summary", title: "Summary", markdown: PASSAGE }], decisions: [], threads: [],
    gate: { state: "waiting", reason: null, required: 1, signed: 0, waiting_on: ["u_me"], reviewers: [{ sub: "u_me", required: true, status: "waiting", you: true }] } };
  const calls: string[] = [];
  const now = async () => plan;
  // The web host: every server call the reader makes, none of the app-only ones (decidePlan,
  // keep, workers, the live text), and an Open in brindle of its own.
  const host: PlanReaderClient = {
    plan: now, replyPlan: now, resolvePlanThread: now, suggestPlan: now, acceptPlanSuggestion: now, rejectPlanSuggestion: now, editPlan: now, confirmPlan: now,
    commentPlan: async (_id, _rev, _anchor, text) => { calls.push(`comment ${text}`); return plan; },
    sharePlan: now, setPlanReviewers: now, syncPlan: now, overridePlanPolicy: now,
    libraryPeople: async () => ({ people: [], me: "u_me" }), docScopes: async () => ({ scopes: [] }), planPeople: async () => ({ people: [] }),
    signOffPlan: async () => {
      calls.push("approve");
      return (plan = { ...plan, gate: { ...plan.gate!, state: "ready", signed: 1, waiting_on: [], reviewers: [{ sub: "u_me", required: true, status: "signed_off", you: true }] } });
    },
    openInApp: () => calls.push("open in app"),
  };
  // Any use of the daemon's client is caught here.
  const touched: PropertyKey[] = [];
  const daemon = new Proxy({}, { get: (_t, key) => { touched.push(key); return undefined; } }) as DaemonClient;
  render(inTestStore(createElement(DaemonContext.Provider, { value: daemon },
    createElement(PlanReader, { client: host, visual, onBack: () => {}, onChanged: () => {} })), createAppStore()));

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

  // Share, and Approve from this person's own row in it.
  fireEvent.click(screen.getByRole("button", { name: "Share" }));
  const me = await screen.findByTestId("share-person-u_me");
  await act(async () => fireEvent.click(within(me).getByRole("button", { name: "Approve" })));
  expect(screen.getByTestId("share-person-u_me").dataset.state).toBe("signed_off");

  expect(calls).toEqual(["open in app", "comment Which machine?", "approve"]);
  expect(touched).toEqual([]);
});

it("the reader's files take their server from the reader client, never the daemon's", () => {
  for (const source of [planReaderSource, sharedReaderSource, sharePanelSource, docBarSource]) {
    expect(source).not.toMatch(/api\/context|useDaemon|DaemonContext/);
  }
});
