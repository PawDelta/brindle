import { act, cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, expect, it } from "vitest";
import { toBase64, type Plan, type SharedDesign, type VisualDTO } from "../../../api/client";
import { FakeDaemon } from "../../../test/fakeDaemon";
import { PlanReader } from "./PlanReader";
import { SharedDesignReader } from "./SharedDesignReader";

afterEach(cleanup);

it.each(["sign-off lock", "direct edit in Markdown"])("keeps only Comment for a selection during a %s", async (scenario) => {
  const visual: VisualDTO = { id: "selection-plan", session: "boss", title: "Delivery", kind: "plan", by: "supervisor", rev: 1, created_at: 1, kept: false, unread: false };
  const plan: Plan = {
    ...visual, state: "open", markdown: "", lede: "", queued: 0, decisions: [], split: [], threads: [],
    sections: [{ id: "context", title: "Context", markdown: "Ship small batches." }, { id: "goals", title: "Goals", markdown: "Reduce risk." }],
  };
  const daemon = new FakeDaemon();
  if (scenario === "sign-off lock") {
    plan.shared = true;
    const doc = daemon.seedLive(plan.id, { context: "Frozen passage.", goals: "Reduce risk." }, { plan });
    daemon.setLiveState(plan.id, { lock: "sign_off", version: { id: 1, snapshot: toBase64(doc.export({ mode: "snapshot" })), writers: [], signOffs: [] } });
  }
  const client = daemon.client();
  client.plan = async () => plan;
  render(<PlanReader client={client} visual={visual} onBack={() => {}} onChanged={() => {}} />);
  const page = await screen.findByTestId("plan-doc");
  if (scenario === "direct edit in Markdown") {
    fireEvent.click(screen.getByRole("button", { name: /Viewing/ }));
    fireEvent.click(screen.getByRole("radio", { name: /Editing/ }));
    fireEvent.click(screen.getByRole("button", { name: "Edit Context" }));
    fireEvent.change(screen.getByRole("textbox", { name: "Text of Context" }), { target: { value: "Unsaved changes." } });
    fireEvent.click(screen.getByRole("button", { name: /Editing/ }));
    fireEvent.click(screen.getByTestId("doc-markdown-switch"));
  }
  const passage = await within(page).findByText(scenario === "sign-off lock" ? /Frozen passage/ : /Ship small/);
  const range = document.createRange();
  range.selectNodeContents(passage.firstChild!);
  window.getSelection()!.removeAllRanges();
  window.getSelection()!.addRange(range);
  fireEvent.mouseUp(page);
  const bar = within(page).getByRole("toolbar");
  expect(bar.querySelector('[data-action="comment"]')).toBeTruthy();
  expect(bar.querySelector('[data-action="suggest"]')).toBeNull();
});

it.each(["section boundary", "Markdown source", "scrolled top"])("selection regression: %s", async (scenario) => {
  const markdown = "🚀 Ship **small** batches.";
  const plan: SharedDesign = {
    id: "selection", session: "", title: "Delivery", state: "open", rev: 1,
    markdown, lede: "", sections: [
      { id: "context", title: "Context", markdown },
      { id: "goals", title: "Goals", markdown: "Reduce risk." },
    ],
    decisions: [], split: [], queued: 0, created_at: 1, threads: [],
    me: "u-owner", author: "person", can_comment: true,
  };
  const comments: unknown[] = [];
  render(<SharedDesignReader docId={plan.id} onBack={() => {}} client={{
    sharedDesign: async () => plan,
    libraryPeople: async () => ({ people: [] }),
    writeSharedDesign: async (_, tail, body) => {
      if (tail === "comments") comments.push(body);
      return plan;
    },
  }} />);
  const doc = await screen.findByTestId("plan-doc");
  const start = (await within(doc).findByText(/🚀 Ship/)).firstChild!;
  const range = document.createRange();
  const select = () => {
    window.getSelection()!.removeAllRanges();
    window.getSelection()!.addRange(range);
    fireEvent.mouseUp(doc);
  };
  let quote = "Ship **small";
  if (scenario === "Markdown source") {
    fireEvent.click(screen.getByRole("button", { name: /Viewing/ }));
    fireEvent.click(screen.getByTestId("doc-markdown-switch"));
    const source = within(screen.getByTestId("doc-markdown"));
    range.setStart(source.getByText(/🚀 Ship/).firstChild!, 3);
    range.setEnd(source.getByText("small").firstChild!, 5);
  } else {
    range.setStart(start, 3);
    if (scenario === "section boundary") {
      const next = within(doc).getByText("Reduce risk.").firstChild!;
      range.setEnd(next, 1);
      select();
      expect(screen.queryByRole("toolbar")).toBeNull();
      range.setEnd(next, 0);
      quote = "Ship **small** batches.";
    } else {
      range.setEnd(within(doc).getByText("small").firstChild!, 5);
      doc.scrollTop = 200;
      doc.getBoundingClientRect = () => new DOMRect(0, 0, 640, 480);
      Object.defineProperty(range, "getClientRects", { value: () => [new DOMRect(20, -12, 80, 20)] });
    }
  }
  select();
  const bar = screen.getByRole("toolbar");
  if (scenario === "scrolled top") expect(parseFloat(bar.style.top)).toBeGreaterThan(doc.scrollTop + 8);
  fireEvent.click(bar.querySelector<HTMLElement>('[data-action="comment"]')!);
  const box = within(screen.getByTestId("thread-draft")).getByRole("textbox");
  fireEvent.change(box, { target: { value: "Which batch?" } });
  await act(async () => fireEvent.keyDown(box, { key: "Enter", metaKey: true }));
  expect(comments).toMatchObject([{ text: "Which batch?", anchor: { kind: "text", section: "context", start: 2, quote } }]);
});
