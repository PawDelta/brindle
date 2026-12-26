import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, expect, it } from "vitest";
import { stateAppearance, StateMark } from "./StateMark";

afterEach(cleanup);

it.each([
  ["processing", undefined, "working", "text-work", 0.25],
  ["checks", undefined, "working", "text-work", 0.5],
  ["review", undefined, "working", "text-work", 0.75],
  ["in_review", undefined, "working", "text-work", 0.75],
  ["building", 2 / 6, "working", "text-work", 2 / 6],
  ["building", 0, "working", "text-work", 0],
  ["approved", undefined, "done", "text-pass", undefined],
  ["in-review", undefined, "waiting", "text-ink", undefined],
  ["waiting", undefined, "needs", "text-ink", undefined],
  ["pending", undefined, "none", "text-ink-2", undefined],
  ["failed", undefined, "stopped", "text-ink", undefined],
  ["idle", undefined, "none", "text-ink-2", undefined],
  ["paused", undefined, "none", "text-ink-2", undefined],
  ["queued", undefined, "none", "text-ink-2", undefined],
] as const)("maps %s with progress %s to its mark and word colour", (state, progress, mark, wordClass, fraction) => {
  const appearance = stateAppearance(state, progress);
  expect(appearance).toEqual({ mark, wordClass, fraction });
  render(<StateMark mark={appearance.mark} fraction={appearance.fraction} label={state} />);
  const indicator = screen.getByRole("img", { name: state });
  if (mark === "none") expect(indicator.childNodes).toHaveLength(0);
});
