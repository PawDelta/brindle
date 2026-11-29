import { cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, expect, it } from "vitest";
import { ReaderBar } from "./DocBar";

afterEach(cleanup);

const sections = [
  { id: "context", title: "Context" },
  { id: "goals", title: "Goals" },
  { id: "rollout", title: "Rollout" },
];

it("lists sections in order, marks the one in view, and closes on Escape or selection", () => {
  const pane = document.createElement("div");
  let offset = 200;
  sections.forEach(({ id }, index) => {
    const section = document.createElement("section");
    section.id = `plan-${id}`;
    section.getBoundingClientRect = () => new DOMRect(0, index * 200 - offset, 100, 200);
    pane.append(section);
  });
  const jumps: string[] = [];
  render(<ReaderBar lead={null} title="A plan" sections={sections} scrollPane={{ current: pane }} onJump={(id) => jumps.push(id)} />);

  const trigger = screen.getByRole("button", { expanded: false });
  fireEvent.click(trigger);
  const menu = () => screen.getByTestId("plan-sections-menu");
  const rows = within(menu()).getAllByRole("button");
  expect(rows.map((row) => row.dataset.section)).toEqual(sections.map(({ id }) => id));
  expect(menu().querySelector('[aria-current="true"]')).toBe(rows[1]);
  offset = 0;
  fireEvent.scroll(pane);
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
