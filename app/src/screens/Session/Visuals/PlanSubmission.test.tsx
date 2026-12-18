import { act, cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, expect, it } from "vitest";
import type { SharedDesign, VisualDTO } from "../../../api/client";
import { DaemonError } from "../../../api/errors";
import { atPhase, versionSteps } from "../../../test/planSteps";
import type { PlanDocClient, PlansClient, SharedDesignClient, VisualsClient } from "./client";
import { sharedSource } from "./docSource";
import { PlanReader } from "./PlanReader";

afterEach(cleanup);

it.each([false, true])("a retried shared reply keeps its id (question: %s)", async (question) => {
  const design: SharedDesign = {
    id: "doc_reply_submission", session: "", title: "Workers", rev: 1, state: "open", markdown: "…",
    lede: "", queued: 0, created_at: 1, split: [], sections: [], decisions: [], me: "person",
    threads: [{ id: 1, kind: "comment", rev: 1, author: "teammate", text: "Check the setup.", status: "open", at: 1,
      anchor: { kind: "section", section: "summary", state: "current" }, replies: [] }],
  };
  const saved = new Set<unknown>();
  let responseLost = true;
  const client: SharedDesignClient = {
    sharedDesign: async () => design, libraryPeople: async () => ({ people: [] }),
    writeSharedDesign: async (_doc, _tail, body) => {
      if (!body.client_id || !saved.has(body.client_id)) {
        saved.add(body.client_id);
        const replies = design.threads![0].replies!;
        replies.push({ id: replies.length + 2, author: design.me, text: String(body.text), at: 2 });
      }
      if (responseLost) {
        responseLost = false;
        throw new DaemonError("unreachable", "Connection closed", 0);
      }
      return design;
    },
  };
  const text = "Include the local setup.";
  const id = "saved-reply-draft";
  await expect(sharedSource(client, design.id).reply(1, 1, text, question, id)).rejects.toMatchObject({ code: "unreachable" });
  const received = await sharedSource(client, design.id).reply(1, 1, text, question, id);
  expect(received.threads![0].replies!.map(reply => reply.text)).toEqual([text]);
});

async function startSubmission(outcome: (text: string) => "lost" | "received" | "refused" | "unsent") {
  const visual: VisualDTO = { id: "v_submission", session: "boss", title: "Workers", by: "supervisor", kind: "plan",
    rev: 1, kept: false, unread: false, created_at: 1 };
  const passage = "Workers run locally.";
  let plan = atPhase({ id: visual.id, session: "boss", title: visual.title, rev: 1, state: "open", markdown: "…",
    lede: "", queued: 0, created_at: 1, split: [], sections: [{ id: "summary", title: "Summary", markdown: passage }],
    decisions: [], threads: [] }, "asking");
  const read = async () => plan;
  const committed = new Set<string>();
  const deliveries: string[][] = [];
  const client: PlansClient & PlanDocClient & VisualsClient = {
    visuals: async () => [visual], answerVisual: async () => visual, dismissVisual: async () => visual,
    keepVisual: async () => visual, unkeepVisual: async () => visual, markVisualRead: async () => {},
    plan: read, replyPlan: read, resolvePlanThread: read, suggestPlan: read, acceptPlanSuggestion: read,
    rejectPlanSuggestion: read, editPlan: read, confirmPlan: read, ...versionSteps(() => plan),
    commentPlan: async (_id, rev, anchor, text, _question, submissionId) => {
      const result = outcome(text);
      if (result === "refused") throw new DaemonError("conflict", "Write refused", 409);
      if (result === "unsent") {
        const error = new DaemonError("unreachable", "Connection refused", 0);
        error.requestNotSent = true;
        throw error;
      }
      if (!submissionId || !committed.has(submissionId)) {
        if (submissionId) committed.add(submissionId);
        const threads = plan.threads ?? [];
        plan = { ...plan, threads: [...threads, { id: threads.length + 1, kind: "comment", rev, anchor: { ...anchor, state: "current" },
          author: "person", text, status: "open", at: 1 }] };
      }
      if (result === "lost") throw new DaemonError("unreachable", "Connection closed", 0);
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
  const sendBack = async (value: string) => {
    fireEvent.change(within(screen.getByTestId("thread-draft")).getByRole("textbox"), { target: { value } });
    await act(async () => { fireEvent.click(screen.getByTestId("plan-send-back")); });
  };
  const reopen = async () => {
    view.unmount();
    // Another section changes before the reader reopens. The selected passage is unchanged.
    plan = { ...plan, rev: 2, sections: [...plan.sections, { id: "extra", title: "Extra", markdown: "More context." }] };
    open();
    await screen.findByTestId("thread-draft");
  };
  return { deliveries, sendBack, reopen };
}

it("delivers each comment once when Send back loses the response and the reader reopens", async () => {
  let lost = 2;
  let refused = true;
  const { deliveries, sendBack, reopen } = await startSubmission(() => {
    if (lost-- > 0) return "lost";
    return refused ? "refused" : "received";
  });
  await sendBack("Which workers?");
  await sendBack("Where exactly?");
  await sendBack("Which workers?");
  expect(deliveries).toEqual([]);
  await reopen();
  refused = false;
  await sendBack("Which workers?");
  expect(deliveries).toEqual([["Which workers?", "Where exactly?"]]);
  expect(screen.queryByTestId("thread-draft")).toBeNull();
});

it("bounds ambiguous Send back attempts across remounts without spending history on definite failures", async () => {
  let received = false;
  const { deliveries, sendBack, reopen } = await startSubmission(text => {
    if (received) return "received";
    if (text.startsWith("Refused")) return "refused";
    if (text.startsWith("Unsent")) return "unsent";
    return "lost";
  });
  const ambiguous = Array.from({ length: 21 }, (_, i) => `Comment ${i}`);
  for (const text of ambiguous) await sendBack(text);
  await sendBack("Refused comment");
  await sendBack("Unsent comment");
  await reopen();
  await sendBack(ambiguous[1]);
  await sendBack(ambiguous[0]);
  received = true;
  await sendBack(ambiguous[1]);
  expect(deliveries).toEqual([[...ambiguous, ambiguous[0]]]);
});

it("resends a saved reply draft with its original submission id after a lost response", async () => {
  const visual: VisualDTO = { id: "v_reply_submission", session: "boss", title: "Workers", by: "supervisor", kind: "plan",
    rev: 1, kept: false, unread: false, created_at: 1 };
  let plan = atPhase({ id: visual.id, session: "boss", title: visual.title, rev: 1, state: "open", markdown: "…",
    lede: "", queued: 0, created_at: 1, split: [], sections: [{ id: "summary", title: "Summary", markdown: "Workers run locally." }],
    decisions: [], threads: [{ id: 1, kind: "comment", rev: 1, author: "person", text: "Check the setup.", status: "open", at: 1,
      anchor: { kind: "section", section: "summary", state: "current" } }] }, "asking");
  const read = async () => plan;
  const submissions = new Set<string>();
  let responseLost = true;
  const client: PlansClient & PlanDocClient & VisualsClient = {
    visuals: async () => [visual], answerVisual: async () => visual, dismissVisual: async () => visual,
    keepVisual: async () => visual, unkeepVisual: async () => visual, markVisualRead: async () => {},
    plan: read, commentPlan: read, resolvePlanThread: read, suggestPlan: read, acceptPlanSuggestion: read,
    rejectPlanSuggestion: read, editPlan: read, confirmPlan: read, decidePlan: read, ...versionSteps(() => plan),
    replyPlan: async (_id, _thread, text, _question, submissionId) => {
      if (!submissionId || !submissions.has(submissionId)) {
        if (submissionId) submissions.add(submissionId);
        const thread = plan.threads![0];
        const replies = thread.replies ?? [];
        plan = { ...plan, threads: [{ ...thread, replies: [...replies, { id: replies.length + 2, author: "person", text, at: 2 }] }] };
      }
      if (responseLost) {
        responseLost = false;
        throw new DaemonError("unreachable", "Connection closed", 0);
      }
      return plan;
    },
  };
  const open = () => render(<PlanReader client={client} visual={visual} onBack={() => {}} onChanged={() => {}} />);
  const view = open();
  const thread = () => within(screen.getByTestId("thread-1"));
  const send = () => act(async () => fireEvent.click(thread().getByRole("button", { name: "Send" })));
  fireEvent.click(await within(await screen.findByTestId("thread-1")).findByRole("button", { name: "Reply" }));
  const text = "Include the local setup.";
  fireEvent.change(thread().getByRole("textbox"), { target: { value: text } });
  await send();
  view.unmount();
  open();
  expect((await within(await screen.findByTestId("thread-1")).findByRole<HTMLInputElement>("textbox")).value).toBe(text);
  await send();
  expect(thread().getAllByText(text)).toHaveLength(1);
  expect(thread().queryByRole("textbox")).toBeNull();
  fireEvent.click(thread().getByRole("button", { name: "Reply" }));
  fireEvent.change(thread().getByRole("textbox"), { target: { value: text } });
  await send();
  expect(thread().getAllByText(text)).toHaveLength(2);
});
