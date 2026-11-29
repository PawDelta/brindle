import { act, cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { createRef } from "react";
import { afterEach, expect, it, vi } from "vitest";
import { CommentsButton, ReaderBar } from "./DocBar";

afterEach(cleanup);

const sections = [
  { id: "context", title: "Context" },
  { id: "goals", title: "Goals" },
  { id: "rollout", title: "Rollout" },
];

it("hides the comments tip after a pointer press and still shows it on keyboard focus", () => {
  render(<CommentsButton count={1} requests={{ count: 0, from: "" }} hidden={false} onToggle={() => {}} />);
  const trigger = screen.getByTestId("plan-comments-button");
  const tip = screen.getByTestId("plan-comments-tip");
  // jsdom doesn't track whether focus came from the keyboard or the pointer.
  const focusVisible = vi.spyOn(trigger, "matches").mockReturnValue(false);
  fireEvent.pointerOver(trigger);
  expect.soft(tip.dataset.state).toBe("open");
  fireEvent.pointerDown(trigger);
  act(() => trigger.focus());
  fireEvent.pointerUp(trigger);
  fireEvent.click(trigger);
  fireEvent.pointerOut(trigger);
  expect(trigger).toBe(document.activeElement);
  expect.soft(tip.dataset.state).toBe("closed");

  act(() => trigger.blur());
  focusVisible.mockReturnValue(true);
  act(() => trigger.focus());
  expect.soft(tip.dataset.state).toBe("open");
});

it("lists sections in order, marks the one in view, and closes on Escape or selection", () => {
  const pane = createRef<HTMLDivElement>();
  let offset = 200;
  const jumps: string[] = [];
  render(<>
    <ReaderBar lead={null} title="A plan" sections={sections} scrollPane={pane} onJump={(id) => jumps.push(id)} />
    <div ref={pane}>
      {sections.map(({ id }, index) => (
        <section key={id} id={`plan-${id}`} ref={(node) => {
          if (node) node.getBoundingClientRect = () => new DOMRect(0, index * 200 - offset, 100, 200);
        }} />
      ))}
    </div>
  </>);

  const trigger = within(screen.getByRole("heading", { level: 2 })).getByRole("button", { expanded: false });
  fireEvent.click(trigger);
  const menu = () => screen.getByTestId("plan-sections-menu");
  const rows = within(menu()).getAllByRole("button");
  expect(rows.map((row) => row.dataset.section)).toEqual(sections.map(({ id }) => id));
  expect(menu().querySelector('[aria-current="true"]')).toBe(rows[1]);
  offset = 0;
  fireEvent.scroll(pane.current!);
  expect(menu().querySelector('[aria-current="true"]')).toBe(rows[0]);

  fireEvent.keyDown(trigger, { key: "Escape" });
  expect(screen.queryByTestId("plan-sections-menu")).toBeNull();
  fireEvent.click(trigger);
  fireEvent.click(within(menu()).getAllByRole("button")[2]);
  expect(jumps).toEqual(["rollout"]);
  expect(screen.queryByTestId("plan-sections-menu")).toBeNull();
});

it("renders a plain title when the plan has no sections", () => {
  const { container } = render(<ReaderBar lead={null} title="An empty plan" sections={[]} onJump={() => {}} />);

  expect(container.querySelector("h2[title]")).not.toBeNull();
  expect(container.querySelector("[aria-expanded]")).toBeNull();
  expect(screen.queryByTestId("plan-sections-menu")).toBeNull();
});

it("steps through sections with the bracket keys and leaves text entry alone", () => {
  const jumps: string[] = [];
  render(<>
    <ReaderBar lead={null} title="A plan" sections={sections} onJump={(id) => jumps.push(id)} />
    <textarea />
  </>);

  fireEvent.keyDown(window, { key: "[" });
  fireEvent.keyDown(window, { key: "]" });
  const editor = screen.getByRole("textbox");
  editor.focus();
  fireEvent.keyDown(editor, { key: "]" });
  editor.blur();
  fireEvent.keyDown(window, { key: "]" });
  fireEvent.keyDown(window, { key: "[" });

  expect(jumps).toEqual(["context", "goals", "context"]);
});
