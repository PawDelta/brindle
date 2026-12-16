import { act, cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, expect, it } from "vitest";
import type { SharedDesign } from "../../../api/client";
import { SharedDesignReader } from "./SharedDesignReader";

afterEach(cleanup);

it("posts a named mention from the author's older Library plan with email-only reviewer IDs", async () => {
  const email = "davidflerner@example.test";
  const passage = "Review the new agents page.";
  let plan: SharedDesign = {
    id: "old-library-plan", session: "", title: "Agents page", state: "open", rev: 4,
    markdown: passage, lede: "", sections: [{ id: "summary", title: "Summary", markdown: passage }],
    decisions: [], split: [], queued: 0, created_at: 1, threads: [],
    me: "u-owner", author: "person", can_comment: true,
    gate: { state: "waiting", required: 1, signed: 0, waiting_on: [email],
      reviewers: [{ sub: email, required: true, status: "waiting" }] },
  };
  const requests: unknown[] = [];
  render(<SharedDesignReader docId={plan.id} onBack={() => {}} client={{
    sharedDesign: async () => plan,
    libraryPeople: async () => ({ people: [] }),
    writeSharedDesign: async (id, tail, body) => {
      requests.push({ id, tail, body });
      return plan = { ...plan, threads: [{ id: 1, rev: 4, kind: "comment", status: "open", author: "person", at: 2,
        text: String(body.text), anchor: { kind: "text", section: "summary", start: 0, end: 6, quote: "Review", state: "current" } }] };
    },
  }} />);

  const text = (await screen.findByText(passage)).firstChild!;
  const range = document.createRange();
  range.setStart(text, 0);
  range.setEnd(text, 6);
  window.getSelection()!.removeAllRanges();
  window.getSelection()!.addRange(range);
  fireEvent.mouseUp(screen.getByTestId("plan-doc"));
  fireEvent.click(screen.getByRole("toolbar").querySelector<HTMLElement>('[data-action="comment"]')!);
  const box = within(screen.getByTestId("thread-draft")).getByRole<HTMLTextAreaElement>("textbox");
  fireEvent.change(box, { target: { value: "@david" } });
  const row = within(screen.getByTestId("mention-list")).getByRole("option");
  expect(row.dataset.key).toBe(email);
  expect(row.textContent).not.toContain(email);
  fireEvent.keyDown(box, { key: "Enter" });
  expect(box.value).toBe("@Davidflerner ");
  const comment = `${box.value}can you review?`;
  fireEvent.change(box, { target: { value: comment } });
  await act(async () => fireEvent.keyDown(box, { key: "Enter", metaKey: true }));
  expect(requests).toEqual([{ id: plan.id, tail: "comments", body: {
    rev: 4, anchor: { kind: "text", section: "summary", start: 0, quote: "Review" }, text: comment, client_id: expect.any(String),
  } }]);
  expect((await screen.findByTestId("thread-1")).querySelector('[data-mention="person"]')?.getAttribute("data-key")).toBe(email);
});
