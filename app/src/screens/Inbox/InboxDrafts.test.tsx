import { fireEvent, render, screen } from "@testing-library/react";
import { expect, it } from "vitest";
import { useInboxDraft } from "./inboxDrafts";

function Editor({ revision }: { revision: number }) {
  const draft = useInboxDraft({ item: "review:csv", revision });
  return <textarea aria-label="Review note" {...draft.textarea} />;
}

it.fails("restores a draft and its selection when reopening the same item and revision", () => {
  const { rerender } = render(<Editor revision={2} />);
  const box = screen.getByRole<HTMLTextAreaElement>("textbox");
  fireEvent.change(box, { target: { value: "Keep the totals column" } });
  box.focus();
  box.setSelectionRange(9, 15);
  fireEvent.select(box);

  rerender(null);
  rerender(<Editor revision={2} />);

  const reopened = screen.getByRole<HTMLTextAreaElement>("textbox");
  expect(reopened.value).toBe("Keep the totals column");
  expect([reopened.selectionStart, reopened.selectionEnd]).toEqual([9, 15]);

  rerender(<Editor revision={3} />);
  expect(screen.getByRole<HTMLTextAreaElement>("textbox").value).toBe("");
});
