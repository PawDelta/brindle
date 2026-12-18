import { act, cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, expect, it } from "vitest";
import type { SharedDesign } from "../../../api/client";
import { SharedDesignReader } from "./SharedDesignReader";

afterEach(cleanup);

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
