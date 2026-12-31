import { act, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { clearChatDrafts, Composer, useDraftText } from "../Session/Chat/Composer";
import { ChatProse } from "./ChatProse";

afterEach(() => {
  clearChatDrafts();
  localStorage.clear();
});

function Draft({ draftKey = "chat:long", onSend }: { draftKey?: string; onSend(): void }) {
  const [text, setText] = useDraftText(draftKey);
  return <Composer compact="reply" draftKey={draftKey} value={text} onText={setText} onSend={onSend} placeholder="Reply" />;
}

it("reverses the newline and send keys while expanded and closes after sending", async () => {
  const send = vi.fn();
  render(<Draft onSend={send} />);
  const box = screen.getByRole<HTMLTextAreaElement>("textbox");
  fireEvent.change(box, { target: { value: "first" } });
  expect(fireEvent.keyDown(box, { key: "Enter", shiftKey: true })).toBe(true);
  await act(async () => { expect(fireEvent.keyDown(box, { key: "Enter" })).toBe(false); });
  expect(send).toHaveBeenCalledTimes(1);

  fireEvent.click(screen.getByRole("button", { name: "Expand message" }));
  fireEvent.change(box, { target: { value: "second" } });
  expect(fireEvent.keyDown(box, { key: "Enter" })).toBe(true);
  expect(send).toHaveBeenCalledTimes(1);
  await act(async () => { expect(fireEvent.keyDown(box, { key: "Enter", shiftKey: true })).toBe(false); });
  expect(send).toHaveBeenCalledTimes(2);
  expect(box.value).toBe("");
  expect(screen.queryByRole("toolbar")).toBeNull();
});

it("keeps the draft and its expanded state through toggles and channel switches", () => {
  const send = vi.fn();
  const view = render(<Draft onSend={send} />);
  const box = screen.getByRole<HTMLTextAreaElement>("textbox");
  fireEvent.click(screen.getByRole("button", { name: "Expand message" }));
  fireEvent.change(box, { target: { value: "first paragraph\n\nsecond paragraph" } });
  fireEvent.click(screen.getByRole("button", { name: "Collapse message" }));
  expect(box.value).toBe("first paragraph\n\nsecond paragraph");
  fireEvent.click(screen.getByRole("button", { name: "Expand message" }));
  view.rerender(<Draft draftKey="chat:other" onSend={send} />);
  expect(screen.queryByRole("toolbar")).toBeNull();
  view.rerender(<Draft onSend={send} />);
  expect(screen.getByRole("toolbar")).toBeTruthy();
  expect(box.value).toBe("first paragraph\n\nsecond paragraph");
});

it("keeps paragraphs separate and reveals the end of a long message", () => {
  const { container } = render(<ChatProse text={"First\n\nSecond\n" + "line\n".repeat(20) + "Last"} />);
  expect(container.querySelectorAll("p")).toHaveLength(2);
  expect(screen.queryByText("Last", { exact: false })).toBeNull();
  fireEvent.click(screen.getByRole("button", { expanded: false }));
  expect(screen.getByText("Last", { exact: false })).toBeTruthy();
});

it("leaves Enter to the input method in both layouts", () => {
  const send = vi.fn();
  render(<Draft onSend={send} />);
  const box = screen.getByRole("textbox");
  fireEvent.change(box, { target: { value: "draft" } });
  expect(fireEvent.keyDown(box, { key: "Enter", isComposing: true })).toBe(true);
  fireEvent.click(screen.getByRole("button", { name: "Expand message" }));
  expect(fireEvent.keyDown(box, { key: "Enter", shiftKey: true, keyCode: 229 })).toBe(true);
  expect(send).not.toHaveBeenCalled();
});

it("pastes long prose into the expanded field and keeps a chip in the normal field", () => {
  render(<Draft onSend={vi.fn()} />);
  const box = screen.getByRole<HTMLTextAreaElement>("textbox");
  const prose = "A paragraph of prose.\n\n".repeat(32);
  const paste = () => fireEvent.paste(box, { clipboardData: { getData: () => prose, files: [] } });
  paste();
  expect(box.value).toBe("");
  fireEvent.click(screen.getByRole("button", { name: "Expand message" }));
  paste();
  expect(box.value).toBe(prose);
});
